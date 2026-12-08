// SPDX-License-Identifier: GPL-3.0-or-later
// Identity of the running plugin build, so a client can tell a stale DLL from a current one.
#pragma once

#include <string_view>

namespace devtools
{
    // "<git sha>[-dirty]:<hash of native/>" stamped by tools/pc-build; "unknown" when built by hand.
    [[nodiscard]] std::string_view BuildId();

    // Bumped whenever the client starts to depend on a method, parameter or reply field that older builds lack, so
    // the MCP server can say "the plugin is stale, redeploy it" instead of failing on a missing method later.
    // 3: Magic.aimAt / Magic.castAt, Dialogue.ready|start allowScene + scene details, Session.listSaves mtimeMs.
    // 4: Magic.aimAt / Magic.castAt offsetZ (castAt casts aimed spells along the aim), Combat.cast charge-aware hold.
    // 5: Combat.cast holdMs up to 60000 (was 8000), for long concentration holds.
    inline constexpr int kApiLevel = 5;
}
