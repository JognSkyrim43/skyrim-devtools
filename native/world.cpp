// SPDX-License-Identifier: GPL-3.0-or-later
// COMMUNITY(alandtse/CommonLibSSE-NG@7c27a75da3eb0db080c1f1f63f6df1b7cd733c2a, GPL-3.0-or-later)
// Moving the player between cells and reporting cell changes.
#include "console.h"
#include "events.h"
#include "game.h"
#include "methods.h"
#include "state_common.h"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <format>
#include <numbers>

namespace
{
    using namespace devtools;
    using namespace std::chrono_literals;

    Json DescribeCell(RE::FormID id)
    {
        Json cell{ { "formId", std::format("{:08X}", id) } };
        if (const auto form = RE::TESForm::LookupByID(id)) {
            const auto name = form->GetName();
            const auto editorId = form->GetFormEditorID();
            cell["name"] = name && *name ? Json(name) : Json(nullptr);
            cell["editorId"] = editorId && *editorId ? Json(editorId) : Json(nullptr);
        }
        return cell;
    }

    class CellSink final : public RE::BSTEventSink<RE::BGSActorCellEvent>
    {
    public:
        RE::BSEventNotifyControl ProcessEvent(const RE::BGSActorCellEvent* event,
            RE::BSTEventSource<RE::BGSActorCellEvent>*) override
        {
            if (event && events::Subscribed("cellChange")) {
                auto data = DescribeCell(event->cellID);
                data["entered"] = event->flags == RE::BGSActorCellEvent::CellFlag::kEnter;
                events::Emit("cellChange", std::move(data));
            }
            return RE::BSEventNotifyControl::kContinue;
        }
    };
}

DEVTOOLS_MODULE(World)
{
    events::Declare("cellChange", "The player entered or left a cell: {formId, name, editorId, entered}");
    OnSkseMessage([](SKSE::MessagingInterface::Message& message) {
        if (message.type == SKSE::MessagingInterface::kDataLoaded) {
            static CellSink sink;
            if (const auto player = RE::PlayerCharacter::GetSingleton()) {
                player->AsBGSActorCellEventSource()->AddEventSink(&sink);
            }
        }
    });

    Register("World.centerOnCell", [](const Json& params) {
        AllowOnly(params, { "cell", "loadEpoch" });
        RequirePlayable(params);
        const auto cell = Require<std::string>(params, "cell");
        if (cell.empty() || cell.size() > 128 ||
            !std::ranges::all_of(cell, [](unsigned char c) { return std::isalnum(c) || c == '_'; })) {
            throw RpcError(code::invalidParams, "cell is an editor ID such as WhiterunBanneredMare");
        }
        const auto form = view::FindByEditorId(cell);
        const auto destination = form ? form->As<RE::TESObjectCELL>() : nullptr;
        if (!destination) {
            throw RpcError(code::notFound, "No cell has editor ID " + cell);
        }
        auto details = view::DescribeCell(destination);
        if (const auto world = destination->GetRuntimeData().worldSpace) {
            details["worldspaceFormID"] = view::Hex(world->GetFormID());
        }
        // the fighters stay behind in the old cell, so the flag would otherwise outlive the fight
        const auto stopped = view::ClearPlayerCombat(view::RequirePlayer());
        const auto lines = console::Run("coc " + cell, nullptr);
        return Json{ { "cell", cell }, { "destination", std::move(details) }, { "lines", lines }, { "combatCleared", stopped } };
    // coc runs synchronously and a cell load on a heavy modlist takes over 30 s; answering earlier reports a failure for a load that succeeds
    }, { .thread = Thread::Main, .timeout = 180s });

    Register("World.place", [](const Json& params) {
        using namespace view;
        AllowOnly(params, { "formID", "editorID", "anchorID", "forward", "right", "up", "headingDeg",
            "snap", "probeUp", "probeDown", "clearance", "loadEpoch" });
        RequirePlayable(params);
        const auto base = RequireForm(params)->As<RE::TESBoundObject>();
        if (!base || base->Is(RE::FormType::NPC)) {
            throw RpcError(code::invalidParams, "Need a placeable object base form");
        }
        auto& player = RequirePlayer();
        const auto anchor = params.contains("anchorID") ? RequireRef(params, "anchorID")->As<RE::Actor>() : &player;
        if (!anchor || !anchor->Is3DLoaded() || !anchor->GetParentCell() ||
            (anchor->GetParentCell() != player.GetParentCell() &&
                (!anchor->GetWorldspace() || anchor->GetWorldspace() != player.GetWorldspace()))) {
            throw RpcError(code::invalidParams, "Need a loaded actor in the player's cell or worldspace");
        }
        const auto forward = Optional<float>(params, "forward", 96.0F);
        const auto right = Optional<float>(params, "right", 0.0F);
        const auto up = Optional<float>(params, "up", 0.0F);
        const auto heading = Optional<float>(params, "headingDeg", 0.0F);
        const auto probeUp = Optional<float>(params, "probeUp", 128.0F);
        const auto probeDown = Optional<float>(params, "probeDown", 512.0F);
        const auto clearance = Optional<float>(params, "clearance", 2.0F);
        if (!(std::abs(forward) <= 2048 && std::abs(right) <= 2048 && std::abs(up) <= 2048 &&
              std::isfinite(heading) && probeUp >= 0 && probeUp <= 2048 && probeDown > 0 && probeDown <= 2048 &&
              clearance >= 0 && clearance <= 128)) {
            throw RpcError(code::invalidParams, "Offsets must be within ±2048, heading finite, probe spans within 2048 and clearance 0-128");
        }
        const auto bearing = anchor->GetAngleZ();
        const auto sinYaw = std::sin(bearing), cosYaw = std::cos(bearing);
        auto position = anchor->GetPosition() + RE::NiPoint3{
            forward * sinYaw + right * cosYaw, forward * cosYaw - right * sinYaw, up };
        const auto space = anchor->GetWorldspace();
        const auto cell = space ? RE::TES::GetSingleton()->GetCell(position) : anchor->GetParentCell();
        if (!cell || !cell->IsAttached()) {
            throw RpcError(code::notReady, "The target cell is not loaded");
        }
        Json surface = nullptr;
        if (Optional<bool>(params, "snap", true)) {
            const auto world = cell->GetbhkWorld();
            if (!world) throw RpcError(code::notReady, "No collision world for surface snapping");
            const auto from = position + RE::NiPoint3{ 0, 0, probeUp };
            const auto to = position - RE::NiPoint3{ 0, 0, probeDown };
            const auto scale = RE::bhkWorld::GetWorldScale();
            RE::bhkPickData pick;
            pick.rayInput.from = RE::hkVector4(from * scale);
            pick.rayInput.to = RE::hkVector4(to * scale);
            pick.rayInput.filterInfo.SetCollisionLayer(RE::COL_LAYER::kLOS);
            {
                const RE::BSReadLockGuard guard{ world->worldLock };
                world->PickObject(pick);
            }
            const auto& hit = pick.rayOutput;
            if (!hit.HasHit() || !hit.rootCollidable || hit.normal.quad.m128_f32[2] < 0.25F) {
                throw RpcError(code::notFound, "No upward-facing surface in the downward probe");
            }
            using Layer = RE::COL_LAYER;
            const auto layer = hit.rootCollidable->GetCollisionLayer();
            if (layer == Layer::kBiped || layer == Layer::kCharController || layer == Layer::kDeadBip || layer == Layer::kBipedNoCC) {
                throw RpcError(code::notFound, "An actor is in the downward probe; shift the placement offset");
            }
            position.z = from.z - (probeUp + probeDown) * hit.hitFraction;
            surface = Vec3(position);
            position.z += clearance - static_cast<float>(base->boundData.boundMin.z);
        }
        constexpr auto pi = std::numbers::pi_v<float>;
        const auto yaw = std::remainder(bearing + std::remainder(heading, 360.0F) * pi / 180.0F, 2.0F * pi);
        const auto data = RE::TESDataHandler::GetSingleton();
        const auto ref = data->CreateReferenceAtLocation(base, position, { 0, 0, yaw }, cell, space,
            nullptr, nullptr, {}, false, true).get();
        if (!ref) throw RpcError(code::internal, "The engine did not create a placed reference");
        if (ref->GetPosition().GetDistance(position) > 0.1F) ref->SetPosition(position);
        const auto actual = ref->GetPosition();
        return Json{ { "ok", actual.GetDistance(position) <= 0.1F }, { "requestedPos", Vec3(position) },
            { "refID", Hex(ref->GetFormID()) }, { "formID", Hex(base->GetFormID()) },
            { "anchorID", Hex(anchor->GetFormID()) }, { "pos", Vec3(actual) }, { "surface", surface },
            { "headingDeg", Round(ref->GetAngleZ() * 180.0F / pi) } };
    }, { .thread = Thread::Main });
}
