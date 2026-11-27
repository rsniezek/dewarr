import assert from "node:assert/strict";
import { test } from "node:test";
import {
  editionLabel,
  editionResolution,
  matchBasisLabel,
  queryKeyLabel,
} from "./sourceEvidence.ts";

const RESOLUTION = {
  title: "Bratobójca",
  original_title: "Kinslayer",
  series: "Wojna Lotosowa",
  series_index: "2",
  matched_by: "original-title",
  confidence: "corroborated",
};

test("a release without edition evidence is not a translated edition", () => {
  assert.equal(editionResolution(undefined), null);
  assert.equal(editionResolution(null), null);
  assert.equal(editionResolution("Bratobójca"), null);
  assert.equal(editionResolution([]), null);
  assert.equal(editionResolution({}), null);
  assert.equal(editionResolution({ edition_resolution: "Kinslayer" }), null);
  assert.equal(editionResolution({ edition_resolution: [] }), null);
});

test("the resolution travels with the release details", () => {
  assert.deepEqual(
    editionResolution({ edition_resolution: RESOLUTION }),
    RESOLUTION,
  );
});

test("match bases are shown the way the resolver names them", () => {
  assert.equal(matchBasisLabel("original-title"), "original title");
  assert.equal(matchBasisLabel("isbn"), "ISBN");
  assert.equal(matchBasisLabel("asin"), "ASIN");
  assert.equal(matchBasisLabel("title"), "untranslated title");
  assert.equal(matchBasisLabel("series-volume"), "series and volume");
  // Unknown future bases stay readable instead of disappearing.
  assert.equal(matchBasisLabel("narrator-edition"), "narrator edition");
  assert.equal(matchBasisLabel(null), "");
  assert.equal(matchBasisLabel(""), "");
});

test("the edition label names both sides of the link", () => {
  assert.equal(
    editionLabel({ title: "Bratobójca", original_title: "Kinslayer" }),
    "“Bratobójca” of “Kinslayer”",
  );
  assert.equal(editionLabel({ title: "Bratobójca" }), "“Bratobójca”");
  assert.equal(editionLabel({}), "“translated edition”");
});

test("query provenance is explained instead of exposing plan keys", () => {
  assert.equal(queryKeyLabel("book"), "catalog title");
  assert.equal(queryKeyLabel("edition:title:0"), "translated edition title");
  assert.equal(queryKeyLabel("edition:series:1"), "translated edition series");
  assert.equal(queryKeyLabel("series:0"), "catalog series");
  assert.equal(queryKeyLabel("other:key"), "other key");
});
