// Deploy as a Protected Twilio Function on the device's SIP domain.
exports.handler = function (context, event, callback) {
  const response = new Twilio.twiml.VoiceResponse();
  const e164 = /^\+[1-9]\d{1,14}$/;
  const allowed = (context.BASICSIP_ALLOWED_NUMBERS || "").split(",")
    .map(value => value.trim()).filter(Boolean);
  const to = /^sips?:((?:\+|%2[bB])[1-9]\d{1,14})@([a-z0-9-]+\.sip\.twilio\.com)(?::5061)?(?:;transport=tls)?$/i
    .exec(event.To || "");
  const number = to && to[1].replace(/^%2b/i, "+");
  const endpoint = (context.BASICSIP_ENDPOINT || "").split("@");
  // Twilio can omit SipUsername. The dedicated domain must require digest
  // authentication for calls and authorize only this device's credential.
  if (event.AccountSid !== context.ACCOUNT_SID ||
      !/^AC[0-9a-f]{32}$/i.test(event.AccountSid || "") ||
      !/^SD[0-9a-f]{32}$/i.test(context.BASICSIP_DOMAIN_SID || "") ||
      event.SipDomainSid !== context.BASICSIP_DOMAIN_SID ||
      endpoint.length !== 2 || !/^[a-z0-9_.-]+$/.test(endpoint[0]) ||
      !to || to[2].toLowerCase() !== endpoint[1] ||
      (event.SipUsername !== undefined && event.SipUsername !== endpoint[0]) ||
      !e164.test(context.BASICSIP_CALLER_ID || "") ||
      !allowed.every(value => e164.test(value)) || !allowed.includes(number)) {
    response.reject();
  } else {
    response.dial({ callerId: context.BASICSIP_CALLER_ID, answerOnBridge: true })
      .number(number);
  }
  return callback(null, response);
};
