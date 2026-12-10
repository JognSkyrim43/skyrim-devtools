// SPDX-License-Identifier: GPL-3.0-or-later
// COMMUNITY(alandtse/CommonLibSSE-NG@7c27a75da3eb0db080c1f1f63f6df1b7cd733c2a, GPL-3.0-or-later)
// World queries: nearby references, the crosshair target, forms, globals and game time.
#include "methods.h"
#include "nav_common.h"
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

    struct ArmorItem
    {
        RE::FormID form;
        std::optional<std::pair<RE::FormID, std::uint16_t>> unique;
    };

    struct OutfitHold
    {
        RE::ActorHandle actor;
        std::vector<ArmorItem> original;
        std::set<RE::FormID> keep;
        double until;
        bool active = true;
    };
    std::unordered_map<RE::FormID, OutfitHold> outfitHolds;

    auto ArmorInventory(RE::Actor& actor)
    {
        return actor.GetInventory([](RE::TESBoundObject& object) { return object.Is(RE::FormType::Armor); });
    }

    auto UniqueArmor(RE::ExtraDataList* extra) -> decltype(ArmorItem::unique)
    {
        const auto id = extra ? extra->GetByType<RE::ExtraUniqueID>() : nullptr;
        if (!id) return std::nullopt;
        return std::pair{ id->baseID, id->uniqueID };
    }

    void StripArmor(RE::Actor& actor, const std::set<RE::FormID>& keep)
    {
        auto* equip = RE::ActorEquipManager::GetSingleton();
        for (const auto& [object, item] : ArmorInventory(actor)) {
            const auto id = object->GetFormID();
            const auto& entry = item.second;
            if (!entry || !entry->IsWorn() || keep.contains(id)) continue;
            if (entry->extraLists) {
                for (auto* extra : *entry->extraLists) {
                    if (!extra || !extra->GetWorn()) continue;
                    equip->UnequipObject(&actor, object, extra, 1, nullptr, false, true, false, true);
                }
            }
        }
    }

    RE::ExtraDataList* FindArmorExtra(const RE::InventoryEntryData& entry, const ArmorItem& original)
    {
        if (original.unique && entry.extraLists) {
            for (auto* candidate : *entry.extraLists) {
                if (UniqueArmor(candidate) == original.unique) return candidate;
            }
        }
        return nullptr;
    }

    Json RestoreArmor(RE::Actor& actor, const OutfitHold& hold)
    {
        auto missing = Json::array();
        auto* equip = RE::ActorEquipManager::GetSingleton();
        for (const auto& original : hold.original) {
            const auto inventory = ArmorInventory(actor);
            const auto object = RE::TESForm::LookupByID<RE::TESBoundObject>(original.form);
            const auto row = inventory.find(object);
            if (row == inventory.end() || row->second.first <= 0 || !row->second.second) {
                missing.push_back(Hex(original.form));
                continue;
            }
            const auto& entry = row->second.second;
            auto* extra = FindArmorExtra(*entry, original);
            if (original.unique && !extra) {
                missing.push_back(Hex(original.form));
            } else if (extra ? !extra->GetWorn() : !entry->IsWorn()) {
                equip->EquipObject(&actor, object, extra, 1, nullptr, false, true, false, true);
            }
        }
        const auto worn = ArmorInventory(actor);
        auto failed = Json::array();
        for (const auto& original : hold.original) {
            const auto object = RE::TESForm::LookupByID<RE::TESBoundObject>(original.form);
            const auto row = worn.find(object);
            const auto* entry = row == worn.end() ? nullptr : row->second.second.get();
            auto* extra = entry ? FindArmorExtra(*entry, original) : nullptr;
            if (!entry || (original.unique ? !extra || !extra->GetWorn() : !entry->IsWorn())) {
                failed.push_back(Hex(original.form));
            }
        }
        return { { "restored", missing.empty() && failed.empty() }, { "missing", std::move(missing) },
            { "notEquipped", std::move(failed) } };
    }

    void TickOutfits(nav::Tick& tick)
    {
        static double nextCheck = 0;
        if (outfitHolds.empty() || tick.now < nextCheck) return;
        nextCheck = tick.now + 0.25;
        for (auto it = outfitHolds.begin(); it != outfitHolds.end();) {
            auto& hold = it->second;
            const auto actor = hold.actor.get();
            if (!actor || actor->IsDeleted()) {
                it = outfitHolds.erase(it);
                continue;
            }
            if (hold.active && actor->Is3DLoaded() && !actor->IsDisabled()) {
                if (tick.now >= hold.until || actor->IsDead()) {
                    hold.active = false;
                    if (RestoreArmor(*actor, hold)["restored"] == true) {
                        it = outfitHolds.erase(it);
                        continue;
                    }
                } else {
                    StripArmor(*actor, hold.keep);
                }
            }
            ++it;
        }
    }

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

    Register("Actor.pose", [](const Json& params) {
        AllowOnly(params, { "refID", "event", "loadEpoch" });
        RequirePlayable(params);
        const auto actor = RequireRef(params, "refID")->As<RE::Actor>();
        if (!actor || !actor->Is3DLoaded() || actor->IsDead() || actor->IsDisabled() || actor->IsDeleted()) {
            throw RpcError(code::invalidParams, "Need a loaded, living actor reference");
        }
        const auto event = Require<std::string>(params, "event");
        if (event.empty() || event.size() > 128 || event.find('\0') != std::string::npos) {
            throw RpcError(code::invalidParams, "Give one animation graph event name");
        }
        const auto camera = RE::PlayerCamera::GetSingleton();
        if (actor->IsPlayerRef() && camera && camera->IsInFirstPerson()) {
            throw RpcError(code::notReady, "Switch to third person before playing a pose on the player");
        }
        const bool accepted = actor->NotifyAnimationGraph(RE::BSFixedString(event));
        return Json{ { "ok", accepted }, { "refID", Hex(actor->GetFormID()) }, { "event", event } };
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

    nav::AddTicker(TickOutfits);
    Register("Actor.testOutfit", [](const Json& params) {
        AllowOnly(params, { "refID", "action", "holdS", "keep", "loadEpoch" });
        RequirePlayable(params);
        if (!input::Hooked()) throw RpcError(code::notReady, "The outfit hold needs the input poll hook");
        const auto actor = RequireRef(params, "refID")->As<RE::Actor>();
        if (!actor || actor->IsPlayerRef() || actor->IsDisabled() || actor->IsDeleted() || !actor->Is3DLoaded()) {
            throw RpcError(code::invalidParams, "Need a loaded, enabled NPC reference");
        }
        const auto id = actor->GetFormID();
        const auto action = Optional<std::string>(params, "action", "strip");
        std::lock_guard lock(nav::Lock());
        const auto saved = outfitHolds.find(id);
        if (action == "restore") {
            if (saved == outfitHolds.end()) return Json{ { "restored", true }, { "changed", false }, { "refID", Hex(id) } };
            saved->second.active = false;
            auto result = RestoreArmor(*actor, saved->second);
            if (result["restored"] == true) outfitHolds.erase(saved);
            result["changed"] = true;
            result["refID"] = Hex(id);
            return result;
        }
        if (action != "strip" || actor->IsDead()) {
            throw RpcError(code::invalidParams, "Use strip on a living NPC, or restore");
        }
        const auto seconds = Optional<double>(params, "holdS", 120);
        if (!(seconds >= 1 && seconds <= 900)) throw RpcError(code::invalidParams, "holdS is 1-900 seconds");
        std::set<RE::FormID> keep;
        if (params.contains("keep")) {
            for (const auto& item : Require<std::vector<Json>>(params, "keep")) keep.insert(ParseFormId(item, "keep"));
        } else if (saved != outfitHolds.end()) {
            keep = saved->second.keep;
        }
        // Snapshot all originally worn armor, including any pieces excluded from stripping.
        auto [it, inserted] = outfitHolds.try_emplace(id, OutfitHold{ actor->GetHandle(), {}, keep, nav::Now() + seconds });
        if (inserted) {
            for (const auto& [object, item] : ArmorInventory(*actor)) {
                const auto& entry = item.second;
                if (!entry || !entry->IsWorn() || !entry->extraLists) continue;
                for (auto* extra : *entry->extraLists) {
                    if (extra && extra->GetWorn()) it->second.original.push_back({ object->GetFormID(), UniqueArmor(extra) });
                }
            }
        }
        it->second.keep = std::move(keep);
        it->second.until = nav::Now() + seconds;
        it->second.active = true;
        StripArmor(*actor, it->second.keep);
        auto remaining = Json::array();
        for (const auto& [object, item] : ArmorInventory(*actor)) {
            if (item.second && item.second->IsWorn() && !it->second.keep.contains(object->GetFormID())) {
                remaining.push_back(Hex(object->GetFormID()));
            }
        }
        return Json{ { "refID", Hex(id) }, { "holdS", seconds }, { "holding", true },
            { "stripped", remaining.empty() }, { "remaining", std::move(remaining) } };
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
            std::lock_guard lock(nav::Lock());
            outfitHolds.clear();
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
