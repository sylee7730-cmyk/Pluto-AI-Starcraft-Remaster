#pragma once
#include "session.h"
#include "team_stats.h"
#include <string>
#include <string_view>
#include <vector>

// UTF-8 for SCR's local print_text entry point. Unknown bot text is preserved.
std::vector<std::string> pluto_messages_ko(std::string_view text);
std::vector<std::string> session_messages_ko(const Session& session,std::string_view reason,bool challenge=false);
std::string session_reason_ko(std::string_view reason);  // Short name of why a mode would normally have refused a game.
// What the start-up notice says. Kept apart from the bridge so the wording and its length can be tested.
struct StartNotice {
  std::string bridge_version;
  std::string pause_key;               // empty: no pause hotkey registered
  bool ally_notice=false;              // the game has allies / the mode is for them
  bool ally_as_own=false,ally_stasis=false;
  TeamStatsMode team_stats=TeamStatsMode::off;
  bool never_resigns=false;
  int opponents=0;                     // opponents in a game without allies (1 vs many notice when above 1)
};
// At most two short lines: the bridge and its hotkey, then one line with the settings that matter.
std::vector<std::string> start_notice_ko(const StartNotice& notice);
std::string pluto_overlay_text_ko(std::string_view text);
std::string win_percent_ko(std::string_view value);
double win_probability_percent(double value);
bool parse_win_text(std::string_view text,int& frame,double& value,bool& unavailable);
