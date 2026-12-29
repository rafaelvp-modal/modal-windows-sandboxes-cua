// Skylark Demo: made-up flights, worked out from the route and date alone, so the same search
// always gives the same answer. No network requests.
"use strict";

const AIRLINES = ["Skylark Air", "Nimbus Airways", "Bluefinch", "Aurora Jet", "Cirrus Lines", "Pelican Wings"];
const FLIGHT_COUNT = 6;

function seedFrom(text) {
  let hash = 2166136261;
  for (const char of text) hash = Math.imul(hash ^ char.codePointAt(0), 16777619);
  return hash >>> 0;
}

function randomFrom(seed) {
  return () => {
    seed = (seed + 0x6d2b79f5) >>> 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function clock(minutes) {
  const days = Math.floor(minutes / 1440);
  const inDay = minutes % 1440;
  const time = [Math.floor(inDay / 60), inDay % 60].map((n) => String(n).padStart(2, "0")).join(":");
  return days ? `${time}+${days}` : time;
}

function flightsFor(from, to, date) {
  const key = (city) => city.toLowerCase();
  const route = randomFrom(seedFrom([key(from), key(to)].sort().join("|")));
  const flightMinutes = 70 + Math.floor(route() * 120);
  const basePrice = 45 + Math.floor(route() * 90);
  const random = randomFrom(seedFrom([key(from), key(to), date].join("|")));
  return AIRLINES.slice(0, FLIGHT_COUNT).map((airline, i) => {
    const departs = 360 + i * 150 + Math.floor(random() * 24) * 5;
    const stops = random() < 0.6 ? 0 : random() < 0.8 ? 1 : 2;
    const arrives = departs + flightMinutes + stops * (80 + Math.floor(random() * 12) * 5);
    const price = basePrice + Math.floor(random() * 110) - stops * 12;
    return { airline, departs, arrives, stops, price };
  });
}

function stopsText(stops) {
  return stops === 0 ? "non-stop" : stops === 1 ? "1 stop" : `${stops} stops`;
}

function describe(flight, number) {
  return `Flight ${number}: ${flight.airline}, departs ${clock(flight.departs)}, ` +
    `arrives ${clock(flight.arrives)}, ${stopsText(flight.stops)}, £${flight.price}`;
}

function validDate(text) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(text)) return false;
  const date = new Date(`${text}T00:00:00Z`);
  return !Number.isNaN(date.getTime()) && date.toISOString().startsWith(text);
}

if (typeof module !== "undefined") module.exports = { flightsFor, describe, validDate, clock };

if (typeof document !== "undefined") {
  const $ = (id) => document.getElementById(id);
  let flights = [];
  let sortBy = "departs";

  const cell = (text, className) => {
    const td = document.createElement("td");
    td.textContent = text;
    if (className) td.className = className;
    return td;
  };

  function render() {
    flights.sort((a, b) => a[sortBy] - b[sortBy] || a.departs - b.departs);
    $("sort-price").setAttribute("aria-pressed", String(sortBy === "price"));
    $("sort-departure").setAttribute("aria-pressed", String(sortBy === "departs"));
    $("detail").textContent = "";
    $("rows").replaceChildren(...flights.map((flight, i) => {
      const row = document.createElement("tr");
      const label = describe(flight, i + 1);
      row.setAttribute("aria-label", label);
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "Details";
      button.setAttribute("aria-label", `Details of ${label}`);
      button.addEventListener("click", () => {
        $("detail").textContent = `${label}. One cabin bag included. This is a demo, so it can't be booked.`;
      });
      const last = document.createElement("td");
      last.append(button);
      row.append(
        cell(flight.airline, "airline"), cell(clock(flight.departs)), cell(clock(flight.arrives)),
        cell(stopsText(flight.stops)), cell(`£${flight.price}`, "price"), last,
      );
      return row;
    }));
  }

  $("search").addEventListener("submit", (event) => {
    event.preventDefault();
    const [from, to, date] = ["from", "to", "date"].map((id) => $(id).value.trim());
    const problem = !from || !to ? "Enter both cities."
      : from.toLowerCase() === to.toLowerCase() ? "Choose two different cities."
      : !validDate(date) ? "Enter the date as YYYY-MM-DD." : "";
    $("error").textContent = problem;
    $("results").hidden = Boolean(problem);
    $("empty").hidden = !problem;
    if (problem) return;
    flights = flightsFor(from, to, date);
    sortBy = "departs";
    $("results-title").textContent = `Results for ${from} to ${to} on ${date}`;
    render();
  });
  $("sort-price").addEventListener("click", () => { sortBy = "price"; render(); });
  $("sort-departure").addEventListener("click", () => { sortBy = "departs"; render(); });
}
