// SPDX-License-Identifier: GPL-3.0-or-later
// COMMUNITY(alandtse/CommonLibSSE-NG@7c27a75da3eb0db080c1f1f63f6df1b7cd733c2a, GPL-3.0-or-later)
// World queries: nearby references, the crosshair target, forms, globals and game time.
#include "methods.h"
#include "state_common.h"

#include <algorithm>
#include <cctype>
#include <charconv>
#include <limits>
#include <tuple>
#include <unordered_map>
#include <set>

namespace
{
    using namespace devtools;
    using namespace devtools::view;

    const std::set<std::string> knownTypes{ "actor", "container", "door", "item", "activator", "furniture", "flora" };
    std::unordered_map<RE::FormID, RE::ActorHandle> heldActors;
    std::atomic<std::uint64_t> holdGeneration = 0;
    using ActorFlags = RE::Actor::BOOL_FLAGS;

    std::string Fold(std::string_view name)
    {
        std::string folded(name);
        std::ranges::transform(folded, folded.begin(), [](unsigned char c) { return std::tolower(c); });
        return folded;
    }

    Json ReleaseHolds(const std::set<RE::FormID>& ids = {})
    {
        auto released = Json::array();
        std::erase_if(heldActors, [&](const auto& entry) {
            if (!ids.empty() && !ids.contains(entry.first)) {
                return false;
            }
            if (const auto actor = entry.second.get()) {
                actor->GetActorRuntimeData().boolFlags.reset(ActorFlags::kMovementBlocked);
                released.push_back(Hex(entry.first));
            }
            return true;
        });
        return released;
    }

    class StoryEndSink final : public RE::BSTEventSink<SKSE::ModCallbackEvent>
    {
        RE::BSEventNotifyControl ProcessEvent(const SKSE::ModCallbackEvent* event,
            RE::BSTEventSource<SKSE::ModCallbackEvent>*) override
        {
            if (event && (event->eventName == "OSV_ScriptEnd" || event->eventName == "OSV_ScriptRunEnd")) {
                if (const auto tasks = SKSE::GetTaskInterface()) {
                    const auto generation = holdGeneration.load();
                    tasks->AddTask([generation] {
                        if (holdGeneration == generation) {
                            ReleaseHolds();
                        }
                    });
                }
            }
            return RE::BSEventNotifyControl::kContinue;
        }
    };

    RE::TESGlobal* RequireGlobal(const Json& params)
    {
        const auto form = RequireForm(params);
        const auto global = form->As<RE::TESGlobal>();
        if (!global) {
            throw RpcError(code::invalidParams, "That form is not a global variable");
        }
        return global;
    }

    Json DescribeTime()
    {
        const auto calendar = RE::Calendar::GetSingleton();
        if (!calendar) {
            throw RpcError(code::notReady, "The calendar is not available yet");
        }
        // Read the calendar's globals directly; the engine's formatting helpers are not safe to call here.
        const auto value = [](const RE::TESGlobal* global) { return global ? global->value : 0.0f; };
        const auto hour = value(calendar->gameHour);
        return Json{ { "hour", hour }, { "day", static_cast<int>(value(calendar->gameDay)) },
            { "month", static_cast<int>(value(calendar->gameMonth)) }, { "year", static_cast<int>(value(calendar->gameYear)) },
            { "daysPassed", value(calendar->gameDaysPassed) }, { "timescale", value(calendar->timeScale) } };
    }
}

DEVTOOLS_MODULE(StateWorld)
{
    Register("World.nearby", [](const Json& params) {
        AllowOnly(params, { "radius", "types", "limit" });
        auto& player = RequirePlayer();
        const auto radius = std::clamp(Optional<float>(params, "radius", 1000.0f), 1.0f, 20000.0f);
        const auto limit = std::clamp(Optional<int>(params, "limit", 20), 1, 200);
        std::set<std::string> types;
        if (params.contains("types") && !params["types"].is_null()) {
            for (const auto& type : Require<std::vector<std::string>>(params, "types")) {
                if (!knownTypes.contains(type)) {
                    throw RpcError(code::invalidParams, "types are actor, container, door, item, activator, furniture, flora");
                }
                types.insert(type);
            }
        } else {
            types = { "actor", "container", "door", "item", "activator", "furniture" };
        }

        const auto origin = player.GetPosition();
        std::vector<std::pair<float, RE::TESObjectREFR*>> found;
        const auto tes = RE::TES::GetSingleton();
        if (!tes) {
            throw RpcError(code::notReady, "The world is not available yet");
        }
        tes->ForEachReferenceInRange(&player, radius, [&](RE::TESObjectREFR* ref) {
            if (ref && ref != &player && !ref->IsDisabled() && !ref->IsDeleted() && ref->GetBaseObject() && types.contains(RefCategory(ref))) {
                found.emplace_back(origin.GetDistance(ref->GetPosition()), ref);
            }
            return RE::BSContainer::ForEachResult::kContinue;
        });
        std::ranges::sort(found, [](const auto& a, const auto& b) { return a.first < b.first; });
        auto refs = Json::array();
        for (const auto& [distance, ref] : found) {
            if (static_cast<int>(refs.size()) >= limit) {
                break;
            }
            refs.push_back(DescribeRef(ref, &player));
        }
        return Json{ { "total", found.size() }, { "refs", std::move(refs) } };
    }, { .thread = Thread::Main });

    Register("World.actorRefs", [](const Json& params) {
        AllowOnly(params, { "characterIDs" });
        const auto ids = Require<std::vector<std::string>>(params, "characterIDs");
        if (ids.size() > 64) {
            throw RpcError(code::invalidParams, "characterIDs accepts up to 64 plugin|hex NPC IDs");
        }
        const auto handler = RE::TESDataHandler::GetSingleton();
        if (!handler) {
            throw RpcError(code::notReady, "The game data handler is not available");
        }
        auto& player = RequirePlayer();
        std::unordered_map<RE::TESNPC*, std::vector<std::string>> bases;
        auto out = Json::object();
        for (const auto& id : ids) {
            const auto bar = id.find('|');
            RE::FormID local = 0;
            const auto* end = id.data() + id.size();
            if (bar == std::string::npos || bar == 0) {
                throw RpcError(code::invalidParams, "Expected plugin|hex NPC ID");
            }
            const auto parsed = std::from_chars(id.data() + bar + 1, end, local, 16);
            if (parsed.ec != std::errc{} || parsed.ptr != end || local == 0) {
                throw RpcError(code::invalidParams, "Expected plugin|hex NPC ID");
            }
            out[id] = Json::array();
            const auto plugin = std::string_view(id).substr(0, bar);
            const auto base = plugin == "dynamic" ? RE::TESForm::LookupByID<RE::TESNPC>(local) :
                handler->LookupForm<RE::TESNPC>(local, plugin);
            if (base) {
                bases[base].push_back(id);
            }
        }
        if (bases.empty()) {
            return out;
        }
        // A named NPC's persistent reference can exist even when its 3D or cell is unloaded.
        std::vector<std::pair<RE::NiPointer<RE::Actor>, RE::TESNPC*>> matches;
        {
            const auto [forms, lock] = RE::TESForm::GetAllForms();
            if (!forms) {
                return out;
            }
            const RE::BSReadLockGuard guard{ lock };
            for (const auto& [_, form] : *forms) {
                if (!form || form->GetFormType() != RE::FormType::ActorCharacter) {
                    continue;
                }
                const auto actor = form->As<RE::Actor>();
                if (!actor || actor == &player) {
                    continue;
                }
                auto base = actor->GetActorBase();
                if (base && base->IsDynamicForm()) {
                    if (const auto root = base->GetRootFaceNPC()) {
                        base = root;
                    }
                }
                if (bases.contains(base)) {
                    matches.emplace_back(actor, base);
                }
            }
        }
        for (const auto& [actor, base] : matches) {
            if (actor->IsDead() || actor->IsDisabled() || actor->IsDeleted() || !actor->GetParentCell()) {
                continue;
            }
            const bool sameCell = actor->GetParentCell() == player.GetParentCell();
            const auto world = actor->GetWorldspace();
            const bool localToPlayer = sameCell || (world && world == player.GetWorldspace());
            const Json distance = localToPlayer ? Json(Round(actor->GetPosition().GetDistance(player.GetPosition()))) : Json(nullptr);
            for (const auto& id : bases.at(base)) {
                out[id].push_back({ { "refID", Hex(actor->GetFormID()) }, { "distance", distance },
                    { "loaded", actor->Is3DLoaded() }, { "busy", actor->GetCurrentScene() != nullptr } });
            }
        }
        return out;
    }, { .thread = Thread::Main });

    Register("World.findActors", [](const Json& params) {
        AllowOnly(params, { "name" });
        const auto name = Require<std::string>(params, "name");
        if (name.empty() || name.size() > 128) {
            throw RpcError(code::invalidParams, "name must contain 1 to 128 bytes");
        }
        const auto query = Fold(name);
        auto& player = RequirePlayer();
        std::vector<RE::NiPointer<RE::Actor>> actors;
        {
            const auto [forms, lock] = RE::TESForm::GetAllForms();
            if (forms) {
                const RE::BSReadLockGuard guard{ lock };
                for (const auto& [id, form] : *forms) {
                    if (form && form->GetFormType() == RE::FormType::ActorCharacter && id != player.GetFormID()) {
                        actors.emplace_back(form->As<RE::Actor>());
                    }
                }
            }
        }
        std::vector<Json> matches;
        for (const auto& actor : actors) {
            if (!actor || actor->IsDeleted() || actor->IsDisabled() || actor->IsDead()) {
                continue;
            }
            // A persistent actor in a cell that is not loaded has no parent cell, only the cell it is saved in
            // (Faralda on the College bridge seen from Riverwood); without this, talk_to could not find them.
            const auto cell = actor->GetParentCell() ? actor->GetParentCell() : actor->GetSaveParentCell();
            if (!cell) {
                continue;
            }
            const auto label = RefName(actor.get());
            const auto folded = label ? Fold(label) : std::string{};
            if (!folded.contains(query)) {
                continue;
            }
            const auto world = cell->IsExteriorCell() ? cell->GetRuntimeData().worldSpace : nullptr;
            const bool sameSpace = actor->GetParentCell() && (cell == player.GetParentCell() ||
                                   (world && world == player.GetWorldspace()));
            auto info = DescribeRef(actor.get(), sameSpace ? &player : nullptr);
            info["cell"] = DescribeCell(cell);
            info["sameSpace"] = sameSpace;
            info["loaded"] = actor->Is3DLoaded();
            info["exact"] = folded == query;
            matches.push_back(std::move(info));
        }
        std::ranges::sort(matches, [](const Json& a, const Json& b) {
            const auto rank = [](const Json& entry) {
                return std::tuple{ !entry["exact"].get<bool>(), !entry["loaded"].get<bool>(),
                    entry.value("distance", std::numeric_limits<double>::max()), entry["refID"].get<std::string>() };
            };
            return rank(a) < rank(b);
        });
        const auto total = matches.size();
        if (total > 40) {
            matches.resize(40);
        }
        return Json{ { "refs", matches }, { "total", total } };
    }, { .thread = Thread::Main });

    Register("World.crosshair", [](const Json& params) {
        AllowOnly(params, {});
        auto& player = RequirePlayer();
        const auto pick = RE::CrosshairPickData::GetSingleton();
        if (!pick) {
            throw RpcError(code::notReady, "Crosshair data is not available");
        }
        const auto target = RE::TESObjectREFR::LookupByHandle(pick->GetActiveTarget().native_handle());
        if (!target) {
            return Json{ { "ref", nullptr } };
        }
        auto out = DescribeRef(target.get(), &player);
        if (const auto base = target->GetBaseObject()) {
            RE::BSString text;
            if (base->GetActivateText(&player, text) && text.c_str() && *text.c_str()) {
                out["prompt"] = std::string(text.c_str());
            }
        }
        return Json{ { "ref", std::move(out) } };
    }, { .thread = Thread::Main });

    Register("Form.get", [](const Json& params) {
        AllowOnly(params, { "formID", "editorID" });
        return DescribeForm(RequireForm(params));
    }, { .thread = Thread::Main, .timeout = std::chrono::seconds(15) });

    Register("Ref.get", [](const Json& params) {
        AllowOnly(params, { "refID" });
        const auto ref = RequireRef(params, "refID");
        const auto player = RE::PlayerCharacter::GetSingleton();
        auto out = DescribeRef(ref, player);
        out["cell"] = DescribeCell(ref->GetParentCell() ? ref->GetParentCell() : ref->GetSaveParentCell());
        const auto world = ref->GetWorldspace();
        out["sameSpace"] = player && (ref->GetParentCell() == player->GetParentCell() ||
            (world && world == player->GetWorldspace()));
        if (const auto owner = ref->GetOwner()) {
            out["owner"] = Json{ { "formID", Hex(owner->GetFormID()) }, { "name", Name(owner->GetName()) } };
        }
        out["loaded"] = ref->Is3DLoaded();
        if (const auto location = ref->GetCurrentLocation()) {
            out["location"] = Json{ { "formID", Hex(location->GetFormID()) }, { "name", Name(location->GetName()) } };
        }
        return out;
    }, { .thread = Thread::Main });

    Register("Actor.moveTo", [](const Json& params) {
        AllowOnly(params, { "refID", "destinationID", "hold", "loadEpoch" });
        RequirePlayable(params);
        const auto ref = RequireRef(params, "refID");
        const auto actor = ref->As<RE::Actor>();
        const auto destination = RequireRef(params, "destinationID");
        if (!actor || actor->IsPlayerRef() || actor->IsDead() || actor->IsDeleted() || actor->IsDisabled() ||
            actor->GetCurrentScene() || actor == destination || !destination->GetParentCell() || destination->IsDeleted()) {
            throw RpcError(code::invalidParams, "Need a living, enabled NPC outside scenes and a distinct placed destination");
        }
        Json out{ { "refID", Hex(actor->GetFormID()) }, { "destinationID", Hex(destination->GetFormID()) },
            { "cell", DescribeCell(destination->GetParentCell()) }, { "pos", Vec3(destination->GetPosition()) } };
        if (Optional(params, "hold", false)) {
            ++holdGeneration;
            auto& flags = actor->GetActorRuntimeData().boolFlags;
            if (!flags.any(ActorFlags::kMovementBlocked)) {
                heldActors.try_emplace(actor->GetFormID(), actor->GetHandle());
                flags.set(ActorFlags::kMovementBlocked);
            }
            out["held"] = flags.any(ActorFlags::kMovementBlocked);
        }
        actor->MoveTo(destination);
        return out;
    }, { .thread = Thread::Main });

    Register("Actor.releaseHolds", [](const Json& params) {
        AllowOnly(params, { "refIDs", "loadEpoch" });
        RequirePlayable(params);
        std::set<RE::FormID> ids;
        if (params.contains("refIDs")) {
            for (const auto& id : Require<std::vector<Json>>(params, "refIDs")) {
                ids.insert(ParseFormId(id, "refIDs"));
            }
            if (ids.empty()) {
                return Json{ { "released", Json::array() } };
            }
        }
        return Json{ { "released", ReleaseHolds(ids) } };
    }, { .thread = Thread::Main });

    Register("Actor.testDeath", [](const Json& params) {
        AllowOnly(params, { "refID", "testSave", "kill", "loadEpoch" });
        RequirePlayable(params);
        if (!Require<bool>(params, "testSave")) {
            throw RpcError(code::invalidParams, "testSave=true is required for NPC death fixtures");
        }
        RequireIsolatedSavePath();
        auto& player = RequirePlayer();
        const auto actor = RequireRef(params, "refID")->As<RE::Actor>();
        if (!actor || actor == &player || actor->IsDisabled() || actor->IsDeleted() || !actor->Is3DLoaded()) {
            throw RpcError(code::invalidParams, "Need a loaded, enabled NPC reference");
        }
        ReleaseHolds({ actor->GetFormID() });
        const bool kill = Optional(params, "kill", true);
        if (!actor->IsDead()) {
            auto& flags = actor->GetActorRuntimeData().boolFlags;
            // Per-reference flags include protection from quest aliases. Avoid editing the shared NPC base.
            flags.reset(ActorFlags::kEssential, ActorFlags::kProtected);
            if (kill) {
                actor->KillImpl(&player, 0.0f, true, true);
            }
        }
        const bool dead = actor->IsDead();
        const bool essential = actor->IsEssential();
        const bool protectedActor = actor->IsProtected();
        return Json{ { "refID", Hex(actor->GetFormID()) }, { "dead", dead }, { "essential", essential },
            { "protected", protectedActor }, { "ok", kill ? dead : !essential && !protectedActor } };
    }, { .thread = Thread::Main });

    OnSkseMessage([](SKSE::MessagingInterface::Message& message) {
        if (message.type == SKSE::MessagingInterface::kDataLoaded) {
            if (const auto source = SKSE::GetModCallbackEventSource()) {
                static StoryEndSink sink;
                source->AddEventSink(&sink);
            }
        } else if (message.type == SKSE::MessagingInterface::kPreLoadGame ||
                   message.type == SKSE::MessagingInterface::kNewGame) {
            ReleaseHolds();
        }
    });

    Register("Global.get", [](const Json& params) {
        AllowOnly(params, { "formID", "editorID" });
        const auto global = RequireGlobal(params);
        return Json{ { "formID", Hex(global->GetFormID()) }, { "editorID", Name(global->GetFormEditorID()) }, { "value", Round(global->value, 3) } };
    }, { .thread = Thread::Main, .timeout = std::chrono::seconds(15) });

    Register("Game.time", [](const Json& params) {
        AllowOnly(params, {});
        return DescribeTime();
    }, { .thread = Thread::Main });

    Register("Game.setTimescale", [](const Json& params) {
        AllowOnly(params, { "value" });
        const auto value = Require<float>(params, "value");
        if (!(value >= 0.0f && value <= 10000.0f)) {
            throw RpcError(code::invalidParams, "value is between 0 and 10000 (the default is 20)");
        }
        const auto calendar = RE::Calendar::GetSingleton();
        if (!calendar || !calendar->timeScale) {
            throw RpcError(code::notReady, "The calendar is not available yet");
        }
        calendar->timeScale->value = value;
        return DescribeTime();
    }, { .thread = Thread::Main });
}
