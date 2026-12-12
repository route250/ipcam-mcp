import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";

const html = readFileSync(new URL("../ipcam_mcp/index.html", import.meta.url), "utf8");
const script = html.slice(html.indexOf('  const ttsForm ='), html.indexOf('  function refreshControls()'));
assert.ok(script.includes('const asrIcon'));
const elements = new Map(), connections = [], requests = [];
function node(id) {
  if (!elements.has(id)) elements.set(id, {
    dataset: {}, textContent: "", value: "", disabled: false,
    setAttribute(key, value) { this[key] = value; }
  });
  return elements.get(id);
}
class MockEvents {
  listeners = new Map();
  constructor(url) {
    this.url = url;
    connections.push(this);
  }
  addEventListener(kind, fn) {
    this.listeners.set(kind, fn);
  }
  send(kind, data) {
    this.listeners.get(kind)?.({data: JSON.stringify(data)});
  }
  close() { this.closed = true; }
}
const mic = {value:"usb", options:[{}, {disabled:false}]};
const context = vm.createContext({
  $:node, micSource:mic, micSourcesLoaded:true, EventSource:MockEvents, URLSearchParams, AbortSignal, TextEncoder,
  addEventListener() {},
  async fetch(path, request) {
    requests.push({path,request});
    return {ok:true};
  }
});
vm.runInContext(script, context);
vm.runInContext("refreshSpeechControls()",context);
assert.equal(connections.length, 0, "ASR must be opt-in");
node("asr-toggle").onclick();
const stream=connections[0];
assert.equal(stream.url,"/session?transcribe=1&source=usb");
assert.equal(mic.disabled,true);
stream.send("session", {session:"asr-token"});
assert.equal(node("asr-icon").dataset.state,"waiting");
stream.send("transcription_start", {id:7});
assert.equal(node("asr-icon").dataset.state,"detected");
stream.send("transcription_start", {id:8});
stream.send("transcription_result",{id:8,text:"<b>音声</b>"});
assert.equal(node("asr-result").textContent,"<b>音声</b>");
assert.equal(node("asr-icon").dataset.state,"detected");
stream.send("transcription_result",{id:7,text:"older"});
assert.equal(node("asr-result").textContent,"<b>音声</b>");
assert.equal(node("asr-icon").dataset.state,"waiting");
stream.send("transcription_start",{id:9});
stream.send("transcription_discarded",{id:9});
assert.equal(node("asr-icon").dataset.state,"waiting");

node("tts-text").value="テスト";
node("tts-form").onsubmit({preventDefault(){}});
assert.equal(connections.length,1);
assert.equal(requests[0].path,"/tts");
assert.equal(requests[0].request.headers["X-Audio-Session"],"asr-token");
stream.send("start",{id:1});
assert.equal(node("tts-status").textContent,"読み上げ中");
stream.send("end",{id:1,reason:"completed"});
assert.ok(!stream.closed);
assert.equal(node("tts-send").disabled,false);
node("asr-toggle").onclick();
assert.ok(stream.closed);
assert.equal(node("asr-icon").dataset.state,"off");
assert.equal(mic.disabled,false);

node("tts-form").onsubmit({preventDefault(){}});
const ttsOnly=connections[1];
assert.equal(ttsOnly.url,"/session");
ttsOnly.send("session",{session:"tts-token"});
assert.equal(requests[1].request.headers["X-Audio-Session"],"tts-token");
ttsOnly.send("end",{id:1,reason:"completed"});
assert.ok(ttsOnly.closed);

node("asr-toggle").onclick();
connections[2].onerror();
assert.ok(connections[2].closed);
assert.equal(node("asr-icon").dataset.state,"error");
assert.equal(node("asr-toggle").disabled,false);
console.log("ASR UI, shared TTS, and session error paths passed");
