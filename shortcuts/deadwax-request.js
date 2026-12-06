// deadwax request: the HTTP Shortcuts (Android) Scripting Shortcut that drives
// `deadwax request --serve`. Pairing (GET /pair/<code>) hands the phone this
// script with `base` and `deadwax_token` already filled in. By hand instead:
// paste it into a Scripting Shortcut with `base` changed to your machine's
// tailnet name and the port `tailscale serve` uses, and a global variable
// `deadwax_token` holding the server's REQUEST_TOKEN, and, to share links to it,
// a constant global variable `deadwax_shared` with "Allow receiving value from
// Share dialog" ticked. Pairing rewrites the `const base = "...";` line below,
// so keep it on one line of its own.
// https://asc-lep-ius.github.io/deadwax/phone/shortcut/ says what each prompt does.

const base = "https://deadwax.example-tailnet.ts.net:8443";

// The install's token: every request carries it beside the identity tailscale
// serve vouches for. Kept in a global variable, never in this script.
const token = getVariable("deadwax_token");
if (!token) {
  showDialog(
    "Set the global variable deadwax_token to the server's REQUEST_TOKEN first.",
    "deadwax"
  );
  abort();
}

// What another app's Share menu handed the shortcut, or "" when it was started
// from the home screen. HTTP Shortcuts lists a scripting shortcut under Share
// only when its code holds getVariable("<key>") of a share-receiving variable,
// spelled out as below (#151).
function sharedText() {
  try {
    return String(getVariable("deadwax_shared") || "").trim();
  } catch (error) {
    // A shortcut set up by hand, or paired, before sharing has no such variable.
    return "";
  }
}

// The first link in what was shared, or all of it: some apps share "title link".
function linkIn(text) {
  const found = text.match(/https?:\/\/\S+/);
  return found ? found[0] : text;
}

// A YouTube playlist page; the server still checks every link itself.
const PLAYLIST_LINK = /^(https?:\/\/)?[^\/\s?#]*youtube\.com\/playlist\/?\?/i;
// The key a pasted video's one match comes back under, in place of an MBID.
const VIDEO_KEY_PREFIX = "youtube:";

// A playlist's flat read can take a while on a long playlist.
const READ_TIMEOUT_MS = 300000;

// The answer, or null once the refusal has been shown. Unreachable ends it.
function call(path, options, title) {
  const sent = Object.assign({}, options || {});
  sent.headers = Object.assign({}, sent.headers || {}, { "Authorization": "Bearer " + token });
  const result = sendHttpRequest(base + path, sent);
  if (result.status == "networkError") {
    showDialog("deadwax is not reachable: " + result.networkError, "deadwax");
    abort();
  }
  let answer = null;
  try {
    answer = JSON.parse(result.response.body);
  } catch (error) {
    // tailscale serve answers 502 with no JSON when deadwax is not running.
  }
  if (result.status == "httpError" || answer === null) {
    const why = answer ? answer.error : "HTTP " + result.response.statusCode;
    showDialog("deadwax answered: " + why, title || "deadwax");
    return null;
  }
  return answer;
}

// A pasted YouTube playlist link: confirm, import, and go on as if it was picked.
function importPlaylist(listed) {
  if (!confirm(listed.message)) abort();
  const imported = call("/import", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ youtube_playlist: listed.import.youtube_playlist }),
    timeout: READ_TIMEOUT_MS,
  });
  if (imported === null) abort();
  showDialog(imported.message, imported.name);
  return { slug: imported.slug, name: imported.name };
}

function choosePlaylist() {
  const typed = prompt(
    "Which playlist? A letter or two of its name, nothing for all, or a YouTube playlist link."
  );
  if (typed === null) abort();
  return pickPlaylist(typed);
}

function pickPlaylist(typed) {
  const listed = call("/playlists?q=" + encodeURIComponent(typed), {
    timeout: READ_TIMEOUT_MS,
  });
  if (listed === null) abort();
  if (listed.import) return importPlaylist(listed);
  if (listed.only) {
    // Set when the link pasted is a playlist imported before.
    if (listed.message) showDialog(listed.message, listed.only.name);
    return listed.only;
  }
  if (listed.playlists.length == 0) {
    showDialog(listed.message, "deadwax");
    abort();
  }
  const names = {};
  listed.playlists.forEach(function (p, index) { names["p" + index] = p.name; });
  const picked = showSelection(names, "Into which playlist?");
  if (!picked) abort();
  return listed.playlists[Number(picked.slice(1))];
}

// The recording picked for what was typed, or null once there is none to add.
// A link's one video is taken without a list when `takeVideo` is set.
function pickRecording(typed, title, takeVideo) {
  const found = call("/search?q=" + encodeURIComponent(typed), {}, title);
  if (found === null) return null;
  if (found.matches.length == 0) {
    showDialog(found.message, title);
    return null;
  }
  const only = found.matches.length == 1 ? found.matches[0].mbid : null;
  if (takeVideo && only && only.indexOf(VIDEO_KEY_PREFIX) == 0) return only;
  const recordings = {};
  found.matches.forEach(function (match) { recordings[match.mbid] = match.label; });
  return showSelection(recordings, "Which recording?") || null;
}

function addRecording(mbid, playlist) {
  const added = call("/add", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mbid: mbid, playlist: playlist.slug }),
  }, playlist.name);
  if (added !== null) showDialog(added.message, playlist.name);
}

// One song into the playlist. False once the owner answers nothing.
function addSong(playlist) {
  const typed = prompt("Which song for " + playlist.name + "? Its title and its artist.");
  if (!typed) return false;
  const mbid = pickRecording(typed, playlist.name, false);
  if (mbid) addRecording(mbid, playlist);
  return true;
}

// Shared from another app: a playlist link is imported, anything else is the
// song, read before the playlist is asked so a refused link costs no choice.
function addShared(text) {
  const link = linkIn(text);
  if (PLAYLIST_LINK.test(link)) {
    pickPlaylist(link);
    return;
  }
  const mbid = pickRecording(link, "deadwax", true);
  if (!mbid) abort();
  addRecording(mbid, choosePlaylist());
}

const shared = sharedText();
if (shared) {
  addShared(shared);
} else {
  const playlist = choosePlaylist();
  while (addSong(playlist)) {}
}
