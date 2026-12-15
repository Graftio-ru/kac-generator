const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(require.resolve("../static/card-status.js"), "utf8");
const jobId = "d0994dbee15d";
const operation = "35b2bd7a1ef3da2e374bb97e90ac2c60";
const listPath = `/research/${jobId}/pending-cards`;
const checkPath = `${listPath}/${operation}/reconcile`;
const card = { origin_job_id: jobId, operation_id: operation, position_number: 23,
  host: "s1.test", url: "https://s1.test/card" };

/** Provide only the DOM operations used by the card-status panel. */
function element(tag) {
  return {
    tag, hidden: false, children: [],
    append(...children) { this.children.push(...children); },
    replaceChildren() { this.children.length = 0; },
    setAttribute(name, value) { this[name] = value; },
  };
}

/** Load the actual card panel with a closed fetch boundary and immediate poll timers. */
function view(reconcile, entries = [card], listResponses = [true]) {
  const list = element("ul");
  const panel = element("section");
  const calls = [];
  const context = vm.createContext({
    URL, AbortSignal, setTimeout: resolve => resolve(), engineUrl: () => "",
    document: {
      createElement: element,
      getElementById: id => id === "resultCardStatus" ? panel : list,
    },
    fetch: async (url, options) => {
      calls.push([url, options.method ?? "GET"]);
      if (url === listPath) {
        const ok = listResponses.length > 1 ? listResponses.shift() : listResponses[0];
        return {ok, json: async () => ({origin_job_id: jobId, cards: entries})};
      }
      assert.equal(url, checkPath);
      const response = await reconcile(options.method);
      return {ok: true, json: async () => response};
    },
  });
  vm.runInContext(source, context);
  return { controller: vm.runInContext("cardStatusView", context), list, calls };
}

test("opens the bound card and recovers a lost submission response with GET only", async () => {
  let accepted = false;
  const ui = view(async (method) => {
    if (method === "POST") {
      accepted = true;
      throw new Error("lost response");
    }
    return { ...card, status: accepted ? "done" : "not_requested",
      result: accepted ? {outcome: "observation_present", observation_id: operation} : null };
  }, [card, {...card, operation_id: "a".repeat(32), url: "https://s1.test.evil.test/card"}]);
  assert.equal(await ui.controller.load(jobId), true);
  assert.equal(ui.list.children.length, 1);
  const [link, button, message] = ui.list.children[0].children;
  assert.equal(link.href, card.url);
  assert.equal(link.rel, "noopener noreferrer");
  await Promise.all([button.onclick(), button.onclick()]);
  assert.equal(message.textContent, "По этой операции найдено сохранённое наблюдение.");
  assert.deepEqual(ui.calls, [[listPath, "GET"], [checkPath, "GET"], [checkPath, "POST"], [checkPath, "GET"]]);
});

test("uses a saved no-send result and treats an unavailable runner as unknown", async () => {
  for (const [response, expected] of [
    [{status: "done", result: {outcome: "proven_presend"}}, /запрос поставщику не отправлялся/],
    [{status: "done", result: {outcome: "journal_mismatch"}}, /Исход проверки неизвестен/],
    [{status: "done", result: {outcome: "observation_present", observation_id: "a".repeat(32)}}, /Исход проверки неизвестен/],
    [{status: "uncertain"}, /RUNNER не смог прочитать статус/],
    [{status: "done", result: {outcome: "evidence_unavailable"}}, /RUNNER не смог прочитать статус/],
  ]) {
    const ui = view(async () => ({...card, ...response}));
    await ui.controller.load(jobId);
    const [, button, message] = ui.list.children[0].children;
    await button.onclick();
    assert.match(message.textContent, expected);
    assert.deepEqual(ui.calls, [[listPath, "GET"], [checkPath, "GET"]]);
  }
});

test("a temporary list failure can recover on the next report update", async () => {
  const ui = view(null, [card], [false, true]);
  assert.equal(await ui.controller.load(jobId), false);
  assert.equal(await ui.controller.load(jobId), true);
  assert.equal(await ui.controller.load(jobId), true);
  assert.equal(ui.list.children.length, 1);
  assert.deepEqual(ui.calls, [[listPath, "GET"], [listPath, "GET"]]);
});
