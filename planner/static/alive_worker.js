"use strict";
// One connection for all windows of this browser: it breaks when the last of them is closed. See planner/closing.py.
const ports = [];
let state = "", lost;
function tell(next) {
  state = next;
  for (const port of ports) port.postMessage(state);
}
const source = new EventSource("/alive");
source.onmessage = event => {
  clearTimeout(lost);
  lost = undefined;
  tell(event.data);
};
source.onerror = () => {
  state = "";
  // The browser tries again by itself, unless it gave up.
  lost ||= setTimeout(() => tell("gone"), 4000);
};
onconnect = event => {
  const port = event.ports[0];
  ports.push(port);
  port.onmessage = ({data: page}) => navigator.locks.request(page, () => {
    // The page is gone. If the whole browser is closing, this worker will not live long enough to tell.
    ports.splice(ports.indexOf(port), 1);
    setTimeout(() => fetch("/alive", {method: "POST", body: JSON.stringify({page, number: 0, state: "asleep"})}), 3000);
  });
  if (state) event.ports[0].postMessage(state);
};
