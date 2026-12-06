// SPDX-License-Identifier: GPL-3.0-or-later
// COMMUNITY(alandtse/CommonLibSSE-NG@7c27a75da3eb0db080c1f1f63f6df1b7cd733c2a, GPL-3.0-or-later)
#include "game.h"
#include "menu_util.h"
#include "nav_common.h"
#include "state_common.h"

#include <algorithm>
#include <mutex>
#include <unordered_set>

namespace
{
    using namespace devtools;
    using namespace devtools::view;
    using RE::BSContainer::ForEachResult;

    constexpr float reach = 110.0f;
    std::mutex wakeLock;
    std::uint64_t wakeSerial = 0;
    bool wakeInterrupted = false;

    class WakeSink final : public RE::BSTEventSink<RE::TESSleepStopEvent>
    {
        RE::BSEventNotifyControl ProcessEvent(const RE::TESSleepStopEvent* event,
            RE::BSTEventSource<RE::TESSleepStopEvent>*) override
        {
            if (event) {
                std::lock_guard lock(wakeLock);
                ++wakeSerial;
                wakeInterrupted = event->interrupted;
            }
            return RE::BSEventNotifyControl::kContinue;
        }
    };

    RE::GPtr<RE::SleepWaitMenu> OpenSleepMenu(RE::UI& ui)
    {
        return ui.IsMenuOpen(RE::SleepWaitMenu::MENU_NAME) ? ui.GetMenu<RE::SleepWaitMenu>() : nullptr;
    }

    void CheckBedApproach(const Json& params)
    {
        RequirePlayable(params);
        if (auto& ui = RequireUI(); ui.IsApplicationMenuOpen() || ui.GameIsPaused() ||
            ui.IsMenuOpen(RE::DialogueMenu::MENU_NAME) || ui.IsMenuOpen(RE::Console::MENU_NAME)) {
            throw RpcError(code::notReady, "Close the active menu before approaching a bed");
        }
    }

    std::unordered_set<RE::FormID> OccupiedBeds(RE::PlayerCharacter& player)
    {
        std::unordered_set<RE::FormID> occupied;
        if (const auto cell = player.GetParentCell()) {
            cell->ForEachReference([&](RE::TESObjectREFR* ref) {
                if (const auto actor = ref->As<RE::Actor>()) {
                    if (const auto furniture = actor->GetOccupiedFurniture().get()) {
                        occupied.insert(furniture->GetFormID());
                    }
                }
                return ForEachResult::kContinue;
            });
        }
        return occupied;
    }

    const char* BedIssue(RE::TESObjectREFR& ref, RE::PlayerCharacter& player,
        const std::unordered_set<RE::FormID>& occupied, bool allowTravel = false)
    {
        const auto base = ref.GetBaseObject();
        const auto furniture = base ? base->As<RE::TESFurniture>() : nullptr;
        if (!furniture || !furniture->furnFlags.any(RE::TESFurniture::ActiveMarker::kCanSleep)) {
            return "not-a-bed";
        }
        if (!ref.GetParentCell() || ref.IsDisabled() || ref.IsDeleted() || ref.IsActivationBlocked()) {
            return "bed-unavailable";
        }
        if (ref.GetParentCell() != player.GetParentCell()) {
            return allowTravel ? nullptr : "bed-unavailable";
        }
        if (!ref.Is3DLoaded()) {
            return "bed-unavailable";
        }
        if (occupied.contains(ref.GetFormID())) {
            return "bed-occupied";
        }
        if (ref.IsCrimeToActivate()) {
            return "bed-owned";
        }
        return nullptr;
    }
}

DEVTOOLS_MODULE(Sleep)
{
    OnSkseMessage([](SKSE::MessagingInterface::Message& message) {
        if (message.type == SKSE::MessagingInterface::kDataLoaded) {
            if (const auto holder = RE::ScriptEventSourceHolder::GetSingleton()) {
                static WakeSink sink;
                holder->GetEventSource<RE::TESSleepStopEvent>()->AddEventSink(&sink);
            }
        }
    });

    Register("Sleep.beds", [](const Json& params) {
        AllowOnly(params, { "refID", "loadEpoch" });
        CheckBedApproach(params);
        auto& player = RequirePlayer();
        const auto occupied = OccupiedBeds(player);
        std::vector<Json> beds;
        const auto add = [&](RE::TESObjectREFR& ref, bool explicitRef) {
            const auto issue = BedIssue(ref, player, occupied, explicitRef);
            if (explicitRef || !issue || std::string_view(issue) != "not-a-bed") {
                const bool sameCell = ref.GetParentCell() == player.GetParentCell();
                auto bed = DescribeRef(&ref, sameCell ? &player : nullptr);
                bed["cell"] = DescribeCell(ref.GetParentCell());
                bed["usable"] = !issue;
                if (issue) {
                    bed["reason"] = issue;
                }
                beds.push_back(std::move(bed));
            }
        };
        if (params.contains("refID")) {
            add(*RequireRef(params, "refID"), true);
        } else if (const auto cell = player.GetParentCell()) {
            cell->ForEachReference([&](RE::TESObjectREFR* ref) {
                add(*ref, false);
                return ForEachResult::kContinue;
            });
            std::ranges::sort(beds, [](const Json& a, const Json& b) {
                return a["distance"] < b["distance"];
            });
        }
        return Json{ { "beds", std::move(beds) } };
    }, { .thread = Thread::Main });

    Register("Sleep.activate", [](const Json& params) {
        AllowOnly(params, { "refID", "loadEpoch" });
        CheckBedApproach(params);
        auto& player = RequirePlayer();
        const auto ref = RequireRef(params, "refID");
        if (const auto issue = BedIssue(*ref, player, OccupiedBeds(player))) {
            return Json{ { "activated", false }, { "reason", issue } };
        }
        if (player.GetPosition().GetDistance(ref->GetPosition()) > reach) {
            return Json{ { "activated", false }, { "reason", "out-of-reach" } };
        }
        nav::FaceHeading(player, nav::HeadingTo(player.GetPosition(), ref->GetPosition()));
        return Json{ { "activated", ref->ActivateRef(&player, 0, nullptr, 1, false) } };
    }, { .thread = Thread::Main });

    Register("Sleep.state", [](const Json& params) {
        AllowOnly(params, {});
        auto& ui = RequireUI();
        const auto menu = OpenSleepMenu(ui);
        std::lock_guard lock(wakeLock);
        return Json{ { "open", static_cast<bool>(menu) },
            { "sleeping", menu && menu->GetRuntimeData().isSleeping },
            { "messageBox", ui.IsMenuOpen(RE::MessageBoxMenu::MENU_NAME) },
            { "wakeSerial", wakeSerial }, { "interrupted", wakeInterrupted },
            { "loadEpoch", state::epoch.load() } };
    }, { .thread = Thread::UI });

    Register("Sleep.confirm", [](const Json& params) {
        AllowOnly(params, { "hours", "loadEpoch", "sleeping" });
        RequirePlayable(params);
        auto& ui = RequireUI();
        const auto menu = OpenSleepMenu(ui);
        const auto sleeping = Optional(params, "sleeping", true);
        if (!menu || menu->GetRuntimeData().isSleeping != sleeping || ui.IsMenuOpen(RE::MessageBoxMenu::MENU_NAME)) {
            throw RpcError(code::notReady, "The requested Sleep/Wait menu is not open for input");
        }
        const auto hours = Require<int>(params, "hours");
        auto& root = menu->GetRuntimeData().root;
        auto slider = devtools::menu::Member(root, "HoursSlider");
        RE::GFxValue selected;
        if (hours < 1 || hours > 24 || !slider.IsObject() ||
            !slider.SetMember("value", RE::GFxValue(static_cast<double>(hours))) ||
            !root.Invoke("getSliderValue", &selected) || !selected.IsNumber() || selected.GetNumber() != hours) {
            throw RpcError(code::invalidParams, "The Sleep/Wait slider did not select the requested hours");
        }
        std::lock_guard lock(wakeLock);
        if (!TapControl("Accept")) {
            throw RpcError(code::inputUnavailable, "Could not press Accept in the bed sleep menu");
        }
        return Json{ { "hours", hours }, { "wakeSerial", wakeSerial } };
    }, { .thread = Thread::UI });
}
