import assert from "node:assert/strict";
import test from "node:test";

import { disambiguatedNames, formatAgreement, formatAverage, initialOf } from "./display.ts";
import { parseSocketMessage } from "./socketMessage.ts";

test("malformed socket frames are rejected, valid state passes", () => {
  assert.equal(parseSocketMessage("not json"), null);
  assert.equal(parseSocketMessage('{"type":"state","room":{}}'), null);
  assert.equal(parseSocketMessage('{"type":"mystery"}'), null);
  assert.equal(parseSocketMessage('{"type":"pong"}')?.type, "pong");
  const state = parseSocketMessage(
    JSON.stringify({
      type: "state",
      room: { code: "ABC123", name: "Sprint", host_name: null },
      deck: ["1", "2"],
      participants: [],
      stories: [],
      round: null,
    }),
  );
  assert.equal(state?.type, "state");
});

test("average and agreement never overflow", () => {
  assert.equal(formatAverage(4.6666667), "4.7");
  assert.equal(formatAverage(5), "5");
  assert.equal(formatAverage(null), "No numeric cards");
  assert.equal(formatAgreement(66.666), "67%");
  assert.equal(formatAgreement(140), "100%");
  assert.equal(formatAgreement(null), null);
});

test("duplicate names are distinguishable and initials are safe", () => {
  const labels = disambiguatedNames([
    { id: "aaaa1111", name: "Sam" },
    { id: "bbbb2222", name: "Sam" },
    { id: "cccc3333", name: "Jo" },
  ]);
  assert.notEqual(labels.get("aaaa1111"), labels.get("bbbb2222"));
  assert.equal(labels.get("cccc3333"), "Jo");
  assert.equal(initialOf("  gus"), "G");
  assert.equal(initialOf("   "), "?");
});
