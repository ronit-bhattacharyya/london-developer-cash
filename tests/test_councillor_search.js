// Run with: node --test tests/test_councillor_search.js
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() {
    this.value = "";
    this.textContent = "";
    this._html = "";
    this.children = [];
    this.events = {};
    this.dataset = {};
    this.buttons = [];
  }
  set innerHTML(value) {
    this._html = value;
    this.children = [];
    this.buttons = Array.from(value.matchAll(/class="btn btn-sm copy-councillor-question" data-councillor-index="(\d+)"/g), (match) => {
      const button = new Element();
      button.dataset.councillorIndex = match[1];
      button.textContent = "Copy councillor question";
      button.nextElementSibling = new Element();
      return button;
    });
  }
  get innerHTML() { return this._html + this.children.map((child) => child.innerHTML).join(""); }
  addEventListener(type, callback) { (this.events[type] ||= []).push(callback); }
  dispatch(type) {
    return Promise.all((this.events[type] || []).map((callback) => callback({ target: this, preventDefault() {} })));
  }
  appendChild(child) { this.children.push(child); }
  querySelector() { return new Element(); }
  querySelectorAll(selector) { return selector === ".copy-councillor-question" ? this.buttons : []; }
}

function setup() {
  const html = fs.readFileSync(path.join(__dirname, "../web/standalone.html"), "utf8");
  const script = html.match(/<script>\s*([\s\S]*?)<\/script>/)[1];
  const source = script.slice(0, script.lastIndexOf("    (async () => {"));
  const elements = {};
  const get = (id) => elements[id] ||= new Element();
  get("boroughSelect").value = "Southwark";
  const written = [];
  let failCopy = false;
  const clipboard = { writeText: async (text) => {
    if (failCopy) throw new Error("Clipboard denied");
    written.push(text);
  } };
  const document = { getElementById: get, createElement: () => new Element(), querySelectorAll: () => [] };
  const context = vm.createContext({ document, navigator: { clipboard }, setTimeout() {}, console });
  vm.runInContext(source, context);
  return { get, written, render: (data) => context.renderSearchResults(data), failCopy: () => { failCopy = true; } };
}

function hit(borough, title, question) {
  return {
    lpa_name: borough, site_address: title, pot_id: title, description: title,
    funding_stream: "S106", status: "allocated_unspent", amount_gbp: 1,
    citation: { source_url: "https://council.example/statement.pdf", page_number: "1", verbatim_row_label: title },
    councillor_question_draft: question,
  };
}

test("each record previews its own question and copying the second selects its evidence", async () => {
  const ui = setup();
  const first = "Southwark question: Mandela Way, page 1, row Mandela Way.";
  const second = "Southwark question: Borough Triangle, page 2, row Borough Triangle.";
  ui.render({ results: [hit("Southwark", "Mandela Way", first), hit("Southwark", "Borough Triangle", second)] });
  const box = ui.get("resultsContainer");
  assert.match(box.innerHTML, /Mandela Way, page 1/);
  assert.match(box.innerHTML, /Borough Triangle, page 2/);
  assert.equal(box.buttons.length, 2);
  await box.buttons[1].dispatch("click");
  assert.deepEqual(ui.written, [second]);
  assert.equal(box.buttons[1].nextElementSibling.textContent, "Question copied.");
});

test("clipboard failure leaves the question visible for manual copying", async () => {
  const ui = setup();
  const question = "Southwark question with source evidence.";
  ui.render({ results: [hit("Southwark", "Mandela Way", question)] });
  ui.failCopy();
  const box = ui.get("resultsContainer");
  await box.buttons[0].dispatch("click");
  assert.match(box.buttons[0].nextElementSibling.textContent, /Copy failed.*manually/);
  assert.match(box.innerHTML, /Southwark question with source evidence/);
  assert.deepEqual(ui.written, []);
});

test("changing borough removes the old questions and actions", async () => {
  const ui = setup();
  ui.render({ results: [hit("Southwark", "Mandela Way", "Southwark question")] });
  ui.get("boroughSelect").value = "Wandsworth";
  await ui.get("boroughSelect").dispatch("change");
  const box = ui.get("resultsContainer");
  assert.equal(box.innerHTML, "");
  assert.equal(box.buttons.length, 0);
  ui.render({ results: [hit("Wandsworth", "Wandsworth Bridge", "Wandsworth question")] });
  assert.doesNotMatch(box.innerHTML, /Southwark/);
  await box.buttons[0].dispatch("click");
  assert.deepEqual(ui.written, ["Wandsworth question"]);
});
