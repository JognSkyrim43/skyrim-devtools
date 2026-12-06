// SPDX-License-Identifier: GPL-3.0-or-later
#include "console.h"
#include "state_common.h"

namespace
{
    using namespace devtools;

    constexpr RE::FormID underSaarthal = 0x0001F252;
    constexpr RE::FormID hittingTheBooks = 0x0001F253;
    constexpr RE::FormID goodIntentions = 0x0001F254;
    constexpr RE::FormID containment = 0x0001F255;
    constexpr RE::FormID containmentCreatures[] = {
        0x0001BF71, 0x0001BF73, 0x0001BF72, 0x000799C2, 0x000799C1,
        0x000799BE, 0x000799C0, 0x000799BF, 0x000799C3, 0x000799C4
    };

    RE::TESQuest& VanillaQuest(const Json& params)
    {
        RequirePlayable(params);
        const auto id = Require<std::string>(params, "quest");
        static const std::map<std::string, RE::FormID> forms{
            { "MG02", underSaarthal }, { "MG03", hittingTheBooks }, { "MG04", goodIntentions }, { "MG05", containment }
        };
        const auto form = forms.find(id);
        const auto formID = form == forms.end() ? 0 : form->second;
        auto* quest = formID ? RE::TESForm::LookupByID<RE::TESQuest>(formID) : nullptr;
        const auto source = quest ? quest->GetFile(0) : nullptr;
        const auto winner = quest ? quest->GetFile() : nullptr;
        if (!source || !winner || _stricmp(source->GetFilename().data(), "Skyrim.esm") != 0) {
            throw RpcError(code::invalidParams, "No audited vanilla route for this loaded quest record");
        }
        const auto filename = winner->GetFilename().data();
        // The Start Fixes override preserves MG05's stage/fragment mapping and the ten forced creature aliases.
        if (_stricmp(filename, "Skyrim.esm") != 0 &&
            _stricmp(filename, "Unofficial Skyrim Special Edition Patch.esp") != 0 &&
            !(formID == containment && _stricmp(filename, "College of Winterhold Quest Start Fixes.esp") == 0)) {
            throw RpcError(code::invalidParams, "No audited vanilla route for the winning quest record");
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
        static const std::map<RE::FormID, std::set<unsigned>> auditedStages{
            { underSaarthal, { 10, 20, 25, 30, 40, 50, 60, 70, 200 } },
            { hittingTheBooks, { 10, 20, 30, 60, 200 } },
            { goodIntentions, { 10, 15, 20, 30, 40, 50, 200 } },
            { containment, { 10, 20, 25, 30, 40, 200 } }  // Stage 50 comes from MG05CreatureScript.OnDeath.
        };
        const auto& stages = auditedStages.at(quest.GetFormID());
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
        if (quest.GetFormID() != underSaarthal && quest.GetFormID() != hittingTheBooks) {
            throw RpcError(code::invalidParams, "This route has no quest-item collection step");
        }
        const auto saar = quest.GetFormID() == underSaarthal;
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

    Register("Vanilla.resolveContainment", [](const Json& params) {
        AllowOnly(params, { "quest", "loadEpoch" });
        auto& quest = VanillaQuest(params);
        if (quest.GetFormID() != containment || !quest.IsRunning() || quest.GetCurrentStageID() != 40) {
            throw RpcError(code::notReady, "The Winterhold encounter must be active at MG05 stage 40");
        }
        auto& player = view::RequirePlayer();
        const auto remaining = [](const char* editorID) {
            const auto form = view::RequireForm(Json{ { "editorID", editorID } });
            const auto value = form->As<RE::TESGlobal>();
            if (!value) {
                throw RpcError(code::notReady, "Could not resolve the MG05 creature counter");
            }
            return value->value;
        };
        const auto count = remaining("MG05CreaturesTotal") - remaining("MG05CreaturesKilled");
        std::set<RE::FormID> filled;
        std::vector<RE::Actor*> alive;
        for (auto* alias : quest.aliases) {
            if (!alias || alias->GetVMTypeID() != RE::BGSRefAlias::VMTYPEID) {
                continue;
            }
            const auto ref = static_cast<RE::BGSRefAlias*>(alias)->GetReference();
            if (!ref || std::ranges::find(containmentCreatures, ref->GetFormID()) == std::end(containmentCreatures) ||
                !filled.insert(ref->GetFormID()).second) {
                continue;
            }
            const auto actor = ref->As<RE::Actor>();
            if (!actor || ref->IsDeleted()) {
                throw RpcError(code::notReady, "An MG05 creature alias is invalid");
            }
            if (!actor->IsDead() && !actor->IsDisabled()) {
                if (!actor->Is3DLoaded() || actor->GetWorldspace() != player.GetWorldspace()) {
                    throw RpcError(code::notReady, "An active MG05 creature is not loaded in Winterhold");
                }
                alive.push_back(actor);
            }
        }
        if (filled.size() != std::size(containmentCreatures) || count != static_cast<float>(alive.size())) {
            throw RpcError(code::notReady, "The live MG05 creature aliases do not match the remaining quest count");
        }
        // Let vanilla OnDeath update its own objective counter and advance to stage 50.
        for (auto* actor : alive) {
            if (!actor->IsDead()) {
                actor->KillImpl(&player, 0.0f, true, true);
            }
        }
        return Json{ { "creatures", alive.size() } };
    }, { .thread = Thread::Main });
}

