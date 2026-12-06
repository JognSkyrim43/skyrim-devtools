// SPDX-License-Identifier: GPL-3.0-or-later
#include "console.h"
#include "state_common.h"

namespace
{
    using namespace devtools;

    RE::TESQuest& VanillaQuest(const Json& params)
    {
        RequirePlayable(params);
        const auto id = Require<std::string>(params, "quest");
        const auto formID = id == "MG02" ? 0x0001F252u : id == "MG03" ? 0x0001F253u : 0;
        auto* quest = formID ? RE::TESForm::LookupByID<RE::TESQuest>(formID) : nullptr;
        const auto source = quest ? quest->GetFile(0) : nullptr;
        const auto winner = quest ? quest->GetFile() : nullptr;
        if (!source || !winner || _stricmp(source->GetFilename().data(), "Skyrim.esm") != 0 ||
            (_stricmp(winner->GetFilename().data(), "Skyrim.esm") != 0 &&
                _stricmp(winner->GetFilename().data(), "Unofficial Skyrim Special Edition Patch.esp") != 0)) {
            throw RpcError(code::invalidParams, "No audited vanilla route for this loaded quest record");
        }
        return *quest;
    }

    Json Status(RE::TESQuest& quest)
    {
        return { { "stage", quest.GetCurrentStageID() }, { "running", quest.IsRunning() } };
    }
}

DEVTOOLS_MODULE(VanillaAdvance)
{
    Register("Vanilla.routeState", [](const Json& params) {
        AllowOnly(params, { "quest", "loadEpoch" });
        return Status(VanillaQuest(params));
    }, { .thread = Thread::Main });

    Register("Vanilla.routeStage", [](const Json& params) {
        AllowOnly(params, { "quest", "stage", "expectedStage", "loadEpoch" });
        auto& quest = VanillaQuest(params);
        const auto stage = Require<unsigned>(params, "stage");
        const auto before = quest.GetCurrentStageID();
        const auto expected = Require<unsigned>(params, "expectedStage");
        const std::set<unsigned> stages = quest.GetFormID() == 0x0001F252u ?
            std::set<unsigned>{ 10, 20, 25, 30, 40, 50, 60, 70, 200 } : std::set<unsigned>{ 10, 20, 30, 60, 200 };
        if (!quest.IsRunning() || before != expected || stage <= before || !stages.contains(stage)) {
            throw RpcError(code::notReady, "Quest stage changed or the requested stage is not forward");
        }
        console::Run(std::format("setstage {:08X} {}", quest.GetFormID(), stage), nullptr);
        return Status(quest);
    }, { .thread = Thread::Main });

    Register("Vanilla.routeCollect", [](const Json& params) {
        AllowOnly(params, { "quest", "loadEpoch" });
        auto& player = view::RequirePlayer();
        auto& quest = VanillaQuest(params);
        if (!quest.IsRunning()) {
            throw RpcError(code::notReady, "Start the vanilla quest through play first");
        }
        const auto saar = quest.GetFormID() == 0x0001F252u;
        const std::set<std::string_view> wanted = saar ?
            std::set<std::string_view>{ "MG02AmuletAlias", "MG02EnchantedItem01", "MG02EnchantedItem02", "MG02EnchantedItem03" } :
            std::set<std::string_view>{ "MG03Book01", "MG03Book2", "MG03Book3" };
        std::vector<RE::NiPointer<RE::TESObjectREFR>> refs;
        for (auto* alias : quest.aliases) {
            if (alias && alias->GetVMTypeID() == RE::BGSRefAlias::VMTYPEID && wanted.contains(alias->aliasName.c_str())) {
                auto* ref = static_cast<RE::BGSRefAlias*>(alias)->GetReference();
                if (ref && ref->GetBaseObject() && !ref->As<RE::Actor>()) {
                    refs.emplace_back(ref);
                }
            }
        }
        if (refs.size() != wanted.size()) {
            throw RpcError(code::notReady, "The vanilla quest item aliases are not filled");
        }
        const auto inventory = player.GetInventoryCounts();
        auto items = Json::array();
        for (const auto& ref : refs) {
            const auto found = inventory.find(ref->GetBaseObject());
            const bool carried = found != inventory.end() && found->second > 0;
            if (!carried) {
                // Pick up the quest reference, so vanilla alias OnContainerChanged and the turn-in still see it.
                player.PickUpObject(ref.get(), 1, false, false);
            }
            items.push_back({ { "name", view::Name(ref->GetDisplayFullName()) }, { "alreadyCarried", carried } });
        }
        return Json{ { "items", std::move(items) } };
    }, { .thread = Thread::Main });
}

