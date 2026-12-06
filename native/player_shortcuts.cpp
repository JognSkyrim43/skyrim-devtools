// SPDX-License-Identifier: GPL-3.0-or-later
#include "console.h"
#include "menu_util.h"
#include "state_common.h"

namespace
{
    using namespace devtools;
    using namespace devtools::view;

    RE::GFxValue MapMarkers(RE::GFxMovieView& view)
    {
        for (const auto* path : { "_root.Map.Markers", "_root.MapMenu.Markers", "_root.Markers",
                 "_root.Map._markers", "_root.MapMenu._markers", "_root._markers" }) {
            RE::GFxValue markers;
            if (menu::Resolve(view, path, markers) && markers.IsArray()) {
                return markers;
            }
        }
        return {};
    }
}

DEVTOOLS_MODULE(PlayerShortcuts)
{
    Register("Map.fastTravelSelect", [](const Json& params) {
        AllowOnly(params, { "name" });
        const auto name = Require<std::string>(params, "name");
        const auto view = menu::RequireMovie("MapMenu");
        const auto markers = MapMarkers(*view);
        if (!markers.IsArray() || !markers.GetArraySize()) {
            return Json{ { "status", "loading-markers" } };
        }
        std::vector<RE::GFxValue> matches;
        for (std::uint32_t i = 0; i < markers.GetArraySize(); ++i) {
            RE::GFxValue marker;
            markers.GetElement(i, &marker);
            const auto label = menu::StringOf(menu::Member(marker, "label"));
            if (_stricmp(label.c_str(), name.c_str()) != 0) {
                continue;
            }
            const auto undiscovered = menu::Member(marker, "isUndiscovered");  // SkyUI
            const auto icon = menu::Member(marker, "IconClip");               // vanilla
            if ((undiscovered.IsBool() && undiscovered.GetBool()) ||
                (icon.IsObject() && menu::Member(icon, "UndiscoveredIcon").IsObject())) {
                continue;
            }
            if (undiscovered.IsBool() || icon.IsObject()) {
                matches.push_back(marker);
            }
        }
        if (matches.size() != 1) {
            return Json{ { "status", matches.empty() ? "no-discovered-marker" : "ambiguous-marker" } };
        }
        return Json{ { "status", matches.front().Invoke("MarkerClick", nullptr) ? "selected" : "unsupported-map" } };
    }, { .thread = Thread::UI });

    Register("Playtest.safety", [](const Json& params) {
        AllowOnly(params, { "enabled" });
        RequirePlayable(params);
        const auto enabled = Require<bool>(params, "enabled");
        const bool before = RE::PlayerCharacter::IsGodMode();
        if (before != enabled) {
            console::Run("tgm", nullptr);
        }
        return Json{ { "before", before }, { "enabled", RE::PlayerCharacter::IsGodMode() } };
    }, { .thread = Thread::Main });

    Register("Playtest.starterKit", [](const Json& params) {
        AllowOnly(params, {});
        RequirePlayable(params);
        auto& player = RequirePlayer();
        const auto gold = RE::TESForm::LookupByID<RE::TESBoundObject>(0x0000000F);
        const auto robes = RE::TESForm::LookupByID<RE::TESBoundObject>(0x0010D691);  // College Robes
        constexpr RE::FormID spellIds[] = { 0x00043323, 0x0004D3F2, 0x00012FD0, 0x0004DEEA, 0x000204C3 };
        std::vector<RE::SpellItem*> spells;
        for (const auto id : spellIds) {
            auto* spell = RE::TESForm::LookupByID<RE::SpellItem>(id);
            if (!spell) {
                throw RpcError(code::notFound, "A vanilla admission spell is missing");
            }
            spells.push_back(spell);
        }
        if (!gold || !robes) {
            throw RpcError(code::notFound, "Vanilla gold or College Robes are missing");
        }
        auto learned = Json::array();
        for (auto* spell : spells) {
            player.AddSpell(spell);
            learned.push_back(Name(spell->GetName()));
        }
        player.AddObjectToContainer(gold, nullptr, 500, nullptr);
        player.AddObjectToContainer(robes, nullptr, 1, nullptr);
        return Json{ { "gold", 500 }, { "robes", Name(robes->GetName()) }, { "spells", std::move(learned) } };
    }, { .thread = Thread::Main });
}

