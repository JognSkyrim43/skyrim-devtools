// SPDX-License-Identifier: GPL-3.0-or-later
// COMMUNITY(alandtse/CommonLibSSE-NG@7c27a75da3eb0db080c1f1f63f6df1b7cd733c2a, GPL-3.0-or-later)
// HUD notifications and subtitles as events. Notifications come from a detour on the game's
// notification function; subtitles are sampled into a short history so they survive fading off screen.
#include "events.h"
#include "game.h"
#include "menu_util.h"
#include "methods.h"

#include <MinHook.h>
#include <RE/H/HUDNotifications.h>

#include <algorithm>
#include <chrono>
#include <deque>
#include <mutex>
#include <set>
#include <thread>

namespace
{
    using namespace devtools;
    using namespace std::chrono_literals;

    using ShowFn = void (*)(const char*, const char*, bool);
    ShowFn originalShow = nullptr;

    std::mutex noticeMutex;
    std::deque<std::pair<std::uint64_t, std::string>> notices;
    std::uint64_t noticeSequence = 0;
    constexpr std::size_t noticeLimit = 200;
    std::deque<Json> hudHistory;
    std::uint64_t hudSequence = 0;
    constexpr std::size_t hudLimit = 256;

    // The caller owns noticeMutex, so a cursor sees both HUD streams in observed order.
    void RecordHud(Json entry)
    {
        entry["seq"] = ++hudSequence;
        entry["loadEpoch"] = state::epoch.load();
        hudHistory.push_back(std::move(entry));
        if (hudHistory.size() > hudLimit) {
            hudHistory.pop_front();
        }
    }

    void HookedShow(const char* text, const char* sound, bool cancelIfQueued)
    {
        if (text && *text) {
            std::uint64_t seq = 0;
            {
                std::lock_guard lock(noticeMutex);
                seq = ++noticeSequence;
                notices.emplace_back(seq, text);
                RecordHud({ { "type", "notification" }, { "text", text } });
                if (notices.size() > noticeLimit) {
                    notices.pop_front();
                }
            }
            events::Emit("hudNotification", { { "text", text }, { "seq", seq } });
        }
        originalShow(text, sound, cancelIfQueued);
    }

    bool InstallHook()
    {
        REL::Relocation<std::uintptr_t> target{ RELOCATION_ID(52050, 52933) };
        auto* address = reinterpret_cast<void*>(target.address());
        return MH_CreateHook(address, reinterpret_cast<void*>(&HookedShow), reinterpret_cast<void**>(&originalShow)) == MH_OK &&
               MH_EnableHook(address) == MH_OK;
    }

    using QuestNoticeFn = bool (*)(RE::HUDNotifications*, RE::UIMessage*);
    QuestNoticeFn originalQuestNotice = nullptr;

    bool HookedQuestNotice(RE::HUDNotifications* hud, RE::UIMessage* message)
    {
        const auto count = hud->queue.size();
        const auto handled = originalQuestNotice(hud, message);
        for (auto i = count; i < hud->queue.size(); ++i) {
            const auto& notice = hud->queue[i];
            // The queue holds the localized status and expanded text the HUD displays.
            constexpr auto start = static_cast<int>(RE::HUD_MESSAGE_TYPE::kQuestStarted);
            constexpr auto end = static_cast<int>(RE::HUD_MESSAGE_TYPE::kObjectiveFailed);
            const auto value = static_cast<int>(notice.type.get()) - (REL::Module::IsVR() ? 3 : 0);
            if (value < start || value > end) {
                continue;
            }
            auto objectives = Json::array();
            for (const auto& objective : notice.objectives) {
                objectives.push_back(objective.c_str());
            }
            std::lock_guard lock(noticeMutex);
            RecordHud({ { "type", "questUpdate" }, { "text", notice.text.c_str() },
                { "status", notice.status.c_str() }, { "objectives", std::move(objectives) } });
        }
        return handled;
    }

    bool InstallQuestNoticeHook()
    {
        const REL::Relocation<std::uintptr_t> vtable{ RE::VTABLE_HUDNotifications[0] };
        auto* address = reinterpret_cast<void*>(reinterpret_cast<std::uintptr_t*>(vtable.address())[2]);
        return MH_CreateHook(address, reinterpret_cast<void*>(&HookedQuestNotice),
                   reinterpret_cast<void**>(&originalQuestNotice)) == MH_OK && MH_EnableHook(address) == MH_OK;
    }

    std::string SpeakerName(RE::ObjectRefHandle handle)
    {
        const auto ref = handle.get();
        const auto name = ref ? ref->GetDisplayFullName() : nullptr;
        return name ? name : "";
    }

    std::vector<std::pair<std::string, std::string>> CurrentSubtitles()
    {
        std::vector<std::pair<std::string, std::string>> out;
        for (auto& line : menu::SubtitleSnapshot()) {
            out.emplace_back(std::move(line.name), std::move(line.text));
        }
        return out;
    }

    // Subtitles live for a few seconds in the manager's array; a short poll catches each one.
    void PollSubtitles()
    {
        std::set<std::pair<std::string, std::string>> shown;
        auto epoch = state::epoch.load();
        while (true) {
            std::this_thread::sleep_for(100ms);
            if (!state::dataLoaded) {
                continue;
            }
            if (const auto current = state::epoch.load(); current != epoch) {
                shown.clear();
                epoch = current;
            }
            const auto now = CurrentSubtitles();
            std::set<std::pair<std::string, std::string>> current(now.begin(), now.end());
            for (const auto& line : current) {
                if (!shown.contains(line)) {
                    {
                        std::lock_guard lock(noticeMutex);
                        RecordHud({ { "type", "subtitle" }, { "speaker", line.first }, { "text", line.second } });
                    }
                    events::Emit("subtitle", { { "speaker", line.first }, { "text", line.second } });
                }
            }
            shown = std::move(current);
        }
    }
}

namespace devtools::menu
{
    std::vector<SubtitleLine> SubtitleSnapshot()
    {
        std::vector<SubtitleLine> out;
        if (const auto manager = RE::SubtitleManager::GetSingleton()) {
            {
                // Only copy under the subtitle lock; resolving a speaker takes other engine locks.
                RE::BSSpinLockGuard guard(manager->lock);
                for (const auto& info : manager->subtitles) {
                    if (info.subtitle.c_str() && *info.subtitle.c_str()) {
                        out.push_back({ info.speaker, {}, info.subtitle.c_str() });
                    }
                }
            }
            for (auto& line : out) {
                line.name = SpeakerName(line.speaker);
            }
        }
        return out;
    }

    Json CurrentSubtitleLines()
    {
        auto out = Json::array();
        for (const auto& [speaker, text] : CurrentSubtitles()) {
            out.push_back({ { "speaker", speaker }, { "text", text } });
        }
        return out;
    }
}

DEVTOOLS_MODULE(MenuEvents)
{
    events::Declare("hudNotification", "A HUD notification was shown: {text, seq}");
    events::Declare("subtitle", "A subtitle appeared: {speaker, text}");
    const bool hooked = InstallHook();
    SetCapability("hudEvents", hooked);
    SetCapability("questHudEvents", InstallQuestNoticeHook());
    OnSkseMessage([](SKSE::MessagingInterface::Message& message) {
        if (message.type == SKSE::MessagingInterface::kDataLoaded) {
            // Post-dialogue refusals may use the general subtitle channel, like ambient NPC speech.
            for (const auto* key : { "bDialogueSubtitles:Interface", "bGeneralSubtitles:Interface" }) {
                if (const auto setting = RE::GetINISetting(key)) {
                    setting->data.b = true;
                }
            }
            std::thread(PollSubtitles).detach();
        }
    });

    Register("UI.notifications", [](const Json& params) {
        AllowOnly(params, { "since" });
        const auto since = Optional<std::uint64_t>(params, "since", 0);
        std::lock_guard lock(noticeMutex);
        auto lines = Json::array();
        for (const auto& [seq, text] : notices) {
            if (seq > since) {
                lines.push_back({ { "seq", seq }, { "text", text } });
            }
        }
        return Json{ { "notifications", lines }, { "lastSeq", noticeSequence } };
    }, { .thread = Thread::Any });

    Register("UI.subtitles", [](const Json& params) {
        AllowOnly(params, {});
        return Json{ { "subtitles", menu::CurrentSubtitleLines() } };
    }, { .thread = Thread::UI });

    Register("UI.hudHistory", [hooked](const Json& params) {
        AllowOnly(params, { "since", "limit", "mark" });
        std::lock_guard lock(noticeMutex);
        const auto epoch = state::epoch.load();
        auto lines = Json::array();
        auto cursor = hudSequence;
        std::uint64_t lost = 0;
        if (!Optional(params, "mark", false)) {
            const auto limit = std::clamp(Optional<int>(params, "limit", 50), 1, static_cast<int>(hudLimit));
            const auto since = Optional<std::uint64_t>(params, "since", 0);
            if (since > hudSequence) {
                throw RpcError(code::invalidParams, "HUD cursor is ahead of this process");
            }
            if (params.contains("since") && !hudHistory.empty()) {
                const auto first = hudHistory.front()["seq"].get<std::uint64_t>();
                lost = first > since + 1 ? first - since - 1 : 0;
            }
            for (const auto& entry : hudHistory) {
                if (entry["seq"] > since && entry["loadEpoch"] == epoch) {
                    lines.push_back(entry);
                }
            }
            if (lines.size() > static_cast<std::size_t>(limit)) {
                if (params.contains("since")) {
                    lines.erase(lines.begin() + limit, lines.end());
                    cursor = lines.back()["seq"].get<std::uint64_t>();
                } else {
                    lines.erase(lines.begin(), lines.end() - limit);
                }
            }
        }
        return Json{ { "entries", lines }, { "cursor", cursor }, { "lost", lost },
            { "loadEpoch", epoch }, { "notificationHook", hooked } };
    }, { .thread = Thread::Any });
}
