import assert from "node:assert/strict";
import { test } from "node:test";
import { encounterMonster, mostPicked, through } from "./recap.mjs";

test("through reads data_through as UTC", () => {
  assert.equal(through("2027-01-02 00:20:21.689000"), "Jan 2, 2027 00:20 UTC");
  assert.throws(() => through(""));
});

test("encounterMonster prefers the encounter's namesake", () => {
  const monsters = [{ id: "QUEEN" }, { id: "DECIMILLIPEDE_SEGMENT" }];
  assert.equal(encounterMonster("QUEEN_BOSS", monsters), "QUEEN");
  assert.equal(encounterMonster("DECIMILLIPEDE_ELITE", monsters), "DECIMILLIPEDE_SEGMENT");
  assert.equal(encounterMonster("KAISER_CRAB_BOSS", monsters), "");
});

test("mostPicked ranks base rows by times picked", () => {
  const rows = [
    { id: "A", upgraded: false, picked: 5 },
    { id: "B", upgraded: false, picked: 9 },
    { id: "B", upgraded: true, picked: 0 },
    { id: "C", upgraded: false, picked: 0 },
  ];
  assert.deepEqual(
    mostPicked(rows, 5).map((r) => r.id),
    ["B", "A"],
  );
});
