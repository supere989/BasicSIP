# Optional Twilio call handlers

The wizard's direct speaking test works without either handler. For telephone-number calls, deploy the handler you need as a **Protected** Twilio Function in your account. Twilio checks the webhook signature before invoking a Protected Function. Supply environment variables in the Function's service and enable Twilio's built-in account environment variables for `ACCOUNT_SID`.

Both examples take `BASICSIP_ENDPOINT` as the wizard's device address in the form `username@domain.sip.twilio.com`, without a scheme or parameters.

| Function | Configuration |
| --- | --- |
| `inbound.js` | Set `BASICSIP_INBOUND_NUMBER` to the owned number in E.164 format. Optionally set `BASICSIP_RING_ALSO` to a comma-separated list of additional registered SIP addresses to ring simultaneously. |
| `outbound.js` | Set `BASICSIP_DOMAIN_SID` to the wizard's dedicated SIP domain SID, `BASICSIP_CALLER_ID` to an approved caller ID, and `BASICSIP_ALLOWED_NUMBERS` to the E.164 numbers the device may dial. Use only on a domain where authenticated calls require this device's credential list. |

For an incoming number with an existing call flow, edit its current handler if you want to keep its logic. For example, add `dial.sip("sip:username@domain.sip.twilio.com;secure=true")` alongside existing destinations in the same `<Dial>`. Replacing a webhook with the standalone inbound example replaces the behavior of that webhook, including any voicemail or IVR. Twilio allows up to ten simultaneous destinations.

[Protected Functions](https://www.twilio.com/docs/serverless/functions-assets/functions/visibility) · [Simultaneous SIP dialing](https://www.twilio.com/docs/voice/twiml/sip)
