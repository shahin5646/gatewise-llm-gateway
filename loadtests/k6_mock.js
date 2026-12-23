import http from "k6/http";
import { check } from "k6";

export const options = {
  scenarios: {
    mock_load: {
      executor: "constant-vus",
      vus: 10,
      duration: "15s",
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    http_req_duration: ["p(95)<=100"],
  },
};

const BASE_URL = __ENV.BASE_URL || "http://127.0.0.1:8000";
const API_KEYS = (__ENV.GATEWISE_API_KEYS || __ENV.GATEWISE_API_KEY || "")
  .split(",")
  .map((s) => s.trim())
  .filter(Boolean);

function uuidv4() {
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = Math.floor(Math.random() * 16);
    const v = c === "x" ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

export default function () {
  const apiKey = API_KEYS.length > 0 ? API_KEYS[(__VU - 1) % API_KEYS.length] : "";
  const payload = JSON.stringify({
    model: "auto",
    messages: [{ role: "user", content: "What is the send-money fee?" }],
    max_tokens: 64,
  });
  const params = {
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${apiKey}`,
      "X-Request-ID": uuidv4(),
    },
  };
  const res = http.post(`${BASE_URL}/v1/chat/completions`, payload, params);
  check(res, {
    "status is 200": (r) => r.status === 200,
  });
}
