const { setTimeout: pause } = require("node:timers/promises");

function mockAlarms() {
  const alarms = new Map();
  let listener;
  return {
    async get(name) { return alarms.get(name); },
    async create(name, info) { alarms.set(name, info); },
    async clear(name) { return alarms.delete(name); },
    onAlarm: { addListener(callback) { listener = callback; } },
    fire(name) { if (alarms.has(name)) listener({ name }); }
  };
}

async function waitFor(check, message = "Фоновое действие не завершилось") {
  const deadline = Date.now() + 3000;
  while (Date.now() < deadline) {
    if (check()) return;
    await pause(5);
  }
  throw new Error(message);
}

module.exports = { mockAlarms, waitFor };
