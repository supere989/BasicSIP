const test = require("node:test");
const assert = require("node:assert/strict");
const inbound = require("./inbound").handler;
const outbound = require("./outbound").handler;

class VoiceResponse {
  constructor() { this.actions = []; }
  reject() { this.actions.push(["reject"]); }
  dial(options) {
    this.actions.push(["dial", options]);
    return {
      sip: uri => this.actions.push(["sip", uri]),
      number: to => this.actions.push(["number", to]),
    };
  }
}

global.Twilio = { twiml: { VoiceResponse } };
const context = {
  ACCOUNT_SID: "AC" + "1".repeat(32),
  BASICSIP_DOMAIN_SID: "SD" + "2".repeat(32),
  BASICSIP_ENDPOINT: "desktop@example.sip.twilio.com",
  BASICSIP_RING_ALSO: "mobile@example.sip.twilio.com",
  BASICSIP_INBOUND_NUMBER: "+12025550100",
  BASICSIP_CALLER_ID: "+12025550100",
  BASICSIP_ALLOWED_NUMBERS: "+12025550101",
};
const incoming = { AccountSid: context.ACCOUNT_SID, To: context.BASICSIP_INBOUND_NUMBER };
const outgoing = {
  AccountSid: context.ACCOUNT_SID, SipDomainSid: context.BASICSIP_DOMAIN_SID,
  To: "sip:%2B12025550101@example.sip.twilio.com",
};
function run(handler, config, event) {
  return handler(config, event, (error, result) => {
    assert.equal(error, null);
    return result.actions;
  });
}

test("incoming rings both registered endpoints using secure SIP", () => {
  assert.deepEqual(run(inbound, context, incoming), [
    ["dial", {answerOnBridge: true}],
    ["sip", "sip:desktop@example.sip.twilio.com;secure=true"],
    ["sip", "sip:mobile@example.sip.twilio.com;secure=true"],
  ]);
});
test("incoming rejects wrong account, number, or malformed endpoint", () => {
  for (const [config, event] of [
    [context, {...incoming, AccountSid: ""}],
    [context, {...incoming, To: "+12025550102"}],
    [{...context, BASICSIP_RING_ALSO: "https://example.org"}, incoming],
  ]) assert.deepEqual(run(inbound, config, event), [["reject"]]);
});
test("outgoing dials allowlisted destination with fixed caller ID", () => {
  assert.deepEqual(run(outbound, context, outgoing), [
    ["dial", {callerId: context.BASICSIP_CALLER_ID, answerOnBridge: true}],
    ["number", "+12025550101"],
  ]);
});
test("outgoing rejects unmatched identity, host and destinations", () => {
  for (const patch of [
    {AccountSid: ""}, {SipDomainSid: ""}, {SipUsername: "other"},
    {To: "sip:+12025550101@different.sip.twilio.com"},
    {To: "sip:+12025550199@example.sip.twilio.com"},
  ]) assert.deepEqual(run(outbound, context, {...outgoing, ...patch}), [["reject"]]);
});
