const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const app = fs.readFileSync(require.resolve("../app.js"), "utf8");
const linkCode = app.slice(app.indexOf("/** Open an explicitly linked result"), app.indexOf("/** Restore the newest saved workspace"));
const job = "d43afcf14a22";

/** Run the application's real deep-link handlers with a bounded read-only view. */
function open(search, lookup = async () => true) {
  const calls = [];
  const context = vm.createContext({
    location: {search}, URLSearchParams,
    researchView: {},
    showWorkflowStage: stage => calls.push(stage),
    renderWorkflow: () => calls.push("render"),
    cardStatusView: {load: async jobId => { calls.push(jobId); return lookup(); }},
  });
  vm.runInContext(linkCode, context);
  return {context, calls, handled: context.openCardStatusLink()};
}

test("an exact job link opens the result and performs only the saved-card list read", async () => {
  const {context, calls, handled} = open(`?card-status-job=${job}`);
  await new Promise(setImmediate);
  assert.equal(handled, true);
  assert.deepEqual(calls, ["result", job, "render"]);
  assert.equal(context.researchView.hasCardChecks, true);
});

test("missing, malformed and duplicate link parameters cause no card read", () => {
  assert.equal(open("?other=1").handled, false);
  for (const query of ["?card-status-job=other", `?card-status-job=${job}&card-status-job=${job}`]) {
    const {context, calls} = open(query);
    assert.deepEqual(calls, ["result"]);
    assert.match(context.researchView.cardStatusLinkMessage, /недействительна/);
  }
});

test("a late read cannot change a different result", async () => {
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const {context, calls} = open(`?card-status-job=${job}`, () => pending);
  const replacement = {jobId: "000000000000"};
  context.researchView = replacement;
  release(true);
  await pending;
  await new Promise(setImmediate);
  assert.equal(context.researchView, replacement);
  assert.deepEqual(calls, ["result", job]);
});
