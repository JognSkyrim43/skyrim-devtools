// SPDX-License-Identifier: GPL-3.0-or-later
#include "methods.h"
#include "quest_targets.h"
#include "state_common.h"

namespace
{
    using namespace devtools;
    using namespace devtools::view;

    const char* DisplayedState(RE::QUEST_OBJECTIVE_STATE state)
    {
        switch (state) {
        case RE::QUEST_OBJECTIVE_STATE::kDisplayed: return "displayed";
        case RE::QUEST_OBJECTIVE_STATE::kCompletedDisplayed: return "completed";
        case RE::QUEST_OBJECTIVE_STATE::kFailedDisplayed: return "failed";
        default: return nullptr;
        }
    }

    std::string ObjectiveText(const RE::BGSQuestObjective& objective, const RE::TESQuest& quest, std::uint32_t instance)
    {
        std::string text = Name(objective.displayText.c_str());
        const auto data = std::ranges::find_if(quest.instanceData,
            [instance](const auto* row) { return row && row->id == instance; });
        if (data != quest.instanceData.end()) {
            for (const auto& value : (*data)->valueData) {
                const auto name = value.global ? value.global->GetFormEditorID() : nullptr;
                if (!name || !*name) {
                    continue;
                }
                const auto tag = std::format("<Global={}>", name);
                const auto formatted = std::format("{}", value.value);
                for (auto where = text.find(tag); where != std::string::npos;
                    where = text.find(tag, where + formatted.size())) {
                    text.replace(where, tag.size(), formatted);
                }
            }
        }
        return text;
    }

    Json Marker(RE::TESObjectREFR* ref)
    {
        if (!ref) {
            return nullptr;
        }
        const auto cell = ref->GetParentCell();
        return { { "name", Name(ref->GetDisplayFullName()) }, { "cell", cell ? Name(cell->GetName()) : "" },
            { "position", Vec3(ref->GetPosition()) } };
    }
}

DEVTOOLS_MODULE(Journal)
{
    Register("Journal.read", [](const Json& params) {
        AllowOnly(params, {});
        auto& player = RequirePlayer();
        const auto& instances = REL::Module::IsVR() ? player.GetVRPlayerRuntimeData()->objectives :
            player.GetPlayerRuntimeData().objectives;
        const auto markers = quest::CurrentTargets("", true, true);
        std::map<std::pair<RE::TESQuest*, std::uint32_t>, std::size_t> rows;
        auto journal = Json::array();
        for (const auto& entry : instances) {
            const auto objective = entry.Objective;
            const auto quest = objective ? objective->ownerQuest : nullptr;
            const auto state = DisplayedState(entry.InstanceState);
            if (!quest || !state) {
                continue;
            }
            const bool misc = quest->GetType() == RE::QUEST_DATA::Type::kMiscellaneous;
            if (!quest->IsRunning() || quest->IsCompleted() || (!misc && (!quest->GetName() || !*quest->GetName()))) {
                continue;
            }
            const auto [row, inserted] = rows.emplace(std::pair(quest, entry.instanceID), journal.size());
            if (inserted) {
                RE::BSString description;
                if (!misc) {
                    quest->GetJournalTextForInstance(description, entry.instanceID);
                }
                journal.push_back({ { "title", misc ? "" : Name(quest->GetName()) },
                    { "miscellaneous", misc }, { "tracked", quest->IsActive() },
                    { "description", description.c_str() }, { "objectives", Json::array() } });
            }
            auto visible = Json{ { "text", ObjectiveText(*objective, *quest, entry.instanceID) }, { "state", state }, { "markers", Json::array() } };
            if (entry.instanceID == quest->currentInstanceID && entry.InstanceState == RE::QUEST_OBJECTIVE_STATE::kDisplayed) {
                for (const auto& marker : markers) {
                    if (marker.quest == quest && marker.objectiveIndex == objective->index) {
                        visible["markers"].push_back({ { "map", Marker(marker.target) },
                            { "compass", Marker(marker.tracking ? marker.tracking : marker.target) } });
                    }
                }
            }
            journal[row->second]["objectives"].push_back(std::move(visible));
        }
        return Json{ { "quests", std::move(journal) } };
    }, { .thread = Thread::Main });
}

