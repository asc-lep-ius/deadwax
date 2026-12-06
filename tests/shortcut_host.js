// HTTP Shortcuts' scripting host, as far as shortcuts/deadwax-request.js uses it,
// for the tests that run the script under node (#151).
//
//   node shortcut_host.js <script> <base> <login> <plan.json>
//
// The plan says what the phone's owner answers: `shared` (the share dialog's
// text, or null for no deadwax_shared variable at all), and queues of
// `prompts`, `selections` and `confirms`. Every call the script makes to the
// host is printed as one JSON transcript on stdout. Requests go to the real
// server with curl, synchronously, as the app's sendHttpRequest returns; the
// login header is the one tailscale serve would add.
"use strict";

const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const vm = require("node:vm");

const [scriptPath, base, login, planPath] = process.argv.slice(2);
const plan = JSON.parse(fs.readFileSync(planPath, "utf-8"));
const transcript = { prompts: [], dialogs: [], selections: [], confirms: [], requests: [] };

class Aborted extends Error {}

function next(queue, what) {
  if (!queue || queue.length == 0) throw new Error("the plan has no answer for " + what);
  return queue.shift();
}

function sendHttpRequest(url, options) {
  const sent = options || {};
  const argv = ["--silent", "--show-error", "--request", sent.method || "GET", "--header",
    "Tailscale-User-Login: " + login, "--write-out", "\n%{http_code}"];
  Object.entries(sent.headers || {}).forEach(([name, value]) => {
    argv.push("--header", name + ": " + value);
  });
  if (sent.body) argv.push("--data-binary", sent.body);
  argv.push(url);
  transcript.requests.push((sent.method || "GET") + " " + url.slice(base.length));
  let output;
  try {
    output = execFileSync("curl", argv, { encoding: "utf-8" });
  } catch (error) {
    return { status: "networkError", networkError: String(error.message) };
  }
  const cut = output.lastIndexOf("\n");
  const statusCode = Number(output.slice(cut + 1));
  return {
    status: statusCode < 400 ? "success" : "httpError",
    response: { statusCode: statusCode, body: output.slice(0, cut) },
  };
}

const host = {
  getVariable(key) {
    if (key == "deadwax_token") return plan.token;
    if (key == "deadwax_shared" && plan.shared !== null) return plan.shared;
    throw new Error("no variable " + key);
  },
  prompt(message) {
    transcript.prompts.push(message);
    return next(plan.prompts, "prompt " + message);
  },
  showSelection(options, title) {
    transcript.selections.push({ title: title, options: options });
    return next(plan.selections, "selection " + title);
  },
  confirm(message) {
    transcript.confirms.push(message);
    return next(plan.confirms, "confirm " + message);
  },
  showDialog(message, title) {
    transcript.dialogs.push({ title: title, message: message });
  },
  abort() {
    throw new Aborted();
  },
  sendHttpRequest: sendHttpRequest,
};

const script = fs.readFileSync(scriptPath, "utf-8").replace(
  /^const base = "[^"\n]*";$/m, "const base = " + JSON.stringify(base) + ";"
);
try {
  vm.runInNewContext(script, Object.assign({ JSON: JSON }, host), { filename: scriptPath });
  transcript.ended = "finished";
} catch (error) {
  if (!(error instanceof Aborted)) throw error;
  transcript.ended = "aborted";
}
process.stdout.write(JSON.stringify(transcript));
