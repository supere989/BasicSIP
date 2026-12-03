// Deploy as a Protected Twilio Function. See README.md for its environment.
exports.handler = function (context, event, callback) {
  const response = new Twilio.twiml.VoiceResponse();
  const number = context.BASICSIP_INBOUND_NUMBER;
  const also = (context.BASICSIP_RING_ALSO || "").split(",")
    .map(value => value.trim()).filter(Boolean);
  const targets = [...new Set([context.BASICSIP_ENDPOINT, ...also])];
  const sip = /^[a-z0-9_.-]+@[a-z0-9-]+\.sip\.twilio\.com$/;
  if (event.AccountSid !== context.ACCOUNT_SID ||
      !/^AC[0-9a-f]{32}$/i.test(event.AccountSid || "") ||
      !/^\+[1-9]\d{1,14}$/.test(number || "") || event.To !== number ||
      targets.length > 10 ||
      targets.some(target => !target || !sip.test(target))) {
    response.reject();
  } else {
    const dial = response.dial({ answerOnBridge: true });
    for (const target of targets) dial.sip("sip:" + target + ";secure=true");
  }
  return callback(null, response);
};
