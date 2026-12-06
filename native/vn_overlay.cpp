// SPDX-License-Identifier: GPL-3.0-or-later
#include "game.h"

namespace
{
    using namespace devtools;

    constexpr std::uint32_t requestType = 0x4F535601;
    constexpr std::uint32_t replyType = 0x4F535602;
    std::uint64_t sequence = 0;
    std::uint64_t pendingID = 0;
    ReplyPtr pending;

    // Requests and OStim VN's replies are dispatched on the game thread.
    void ReceiveOverlay(SKSE::MessagingInterface::Message* message)
    {
        if (!message || message->type != replyType || !message->data || message->dataLen > 65536 ||
            !pending || pending->Done()) {
            return;
        }
        const auto data = static_cast<const char*>(message->data);
        auto result = Json::parse(data, data + message->dataLen, nullptr, false);
        if (result.is_object() && result.contains("request") && result["request"] == pendingID) {
            auto reply = std::exchange(pending, {});
            result.erase("request");
            reply->Ok(std::move(result));
        }
    }
}

DEVTOOLS_MODULE(VnOverlay)
{
    OnSkseMessage([](SKSE::MessagingInterface::Message& message) {
        if (message.type == SKSE::MessagingInterface::kPostPostLoad) {
            SKSE::GetMessagingInterface()->RegisterListener("OStimVN", &ReceiveOverlay);
        }
    });

    RegisterDeferred("VN.overlay", [](const Json& params, ReplyPtr reply) {
        AllowOnly(params, { "action", "text", "ordinal" });
        const auto action = Optional<std::string>(params, "action", "read");
        const auto text = Optional<std::string>(params, "text", "");
        if ((action != "read" && action != "pick" && action != "forward") ||
            (action == "pick" && (text.empty() || text.size() > 4096))) {
            throw RpcError(code::invalidParams, "Use read, forward, or pick with the full visible choice text");
        }
        auto payload = Json{ { "action", action } };
        if (action == "pick") {
            payload["text"] = text;
            if (const auto ordinal = params.find("ordinal"); ordinal != params.end()) {
                if (!ordinal->is_number_unsigned() || *ordinal == 0 || ordinal->get<std::uint64_t>() > UINT32_MAX) {
                    throw RpcError(code::invalidParams, "ordinal is a positive one-based choice occurrence");
                }
                payload["ordinal"] = *ordinal;
            }
        }
        if (pending && !pending->Done()) {
            throw RpcError(code::busy, "The overlay has a request pending");
        }
        pendingID = ++sequence;
        pending = std::move(reply);
        payload["request"] = pendingID;
        auto request = payload.dump();
        if (!SKSE::GetMessagingInterface()->Dispatch(requestType, request.data(),
                 static_cast<std::uint32_t>(request.size()), "OStimVN")) {
            auto failed = std::exchange(pending, {});
            failed->Ok(Json{ { "ok", false }, { "reason", "ostim-vn-overlay-bridge-unavailable" } });
        }
    }, { .thread = Thread::Main, .timeout = std::chrono::seconds(5) });
}

