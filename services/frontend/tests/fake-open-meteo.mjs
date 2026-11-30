// Stands in for Open-Meteo in UI tests: 7 days from today (UTC), the fields weather-service reads.
// Usage: node tests/fake-open-meteo.mjs PORT
import { createServer } from "node:http";

const port = Number(process.argv[2]);

createServer((request, response) => {
  const url = new URL(request.url, "http://localhost");
  if (url.pathname !== "/v1/forecast") {
    response.writeHead(404).end();
    return;
  }
  const today = new Date();
  const time = Array.from({ length: 7 }, (_, i) =>
    new Date(Date.UTC(today.getUTCFullYear(), today.getUTCMonth(), today.getUTCDate() + i))
      .toISOString()
      .slice(0, 10),
  );
  response.writeHead(200, { "content-type": "application/json" });
  response.end(
    JSON.stringify({
      utc_offset_seconds: 0,
      daily: {
        time,
        et0_fao_evapotranspiration: [5.1, 5.3, 4.8, 5.0, 5.6, 5.2, 4.9],
        rain_sum: [0, 0, 0, 0, 0, 0, 0],
      },
    }),
  );
}).listen(port, "127.0.0.1");
