// Exact money in the browser: amounts arrive as decimal strings ("-1234.50", never "-1,234.5") and are
// added as BigInt minor units, so no total shown here is ever a float.

// An amount string in minor units, exactly.
export function minor(amount, places) {
  const neg = amount.startsWith("-");
  const [whole, frac = ""] = amount.replace(/^[-+]/, "").split(".");
  const units = BigInt(whole || "0") * 10n ** BigInt(places) + BigInt((frac + "0".repeat(places)).slice(0, places) || "0");
  return neg ? -units : units;
}

export function fromMinor(units, places) {
  const neg = units < 0n;
  const s = (neg ? -units : units).toString().padStart(places + 1, "0");
  const out = places ? `${s.slice(0, -places)}.${s.slice(-places)}` : s;
  return neg ? `-${out}` : out;
}

// "1234.5" -> "1,234.50" for display (grouping only: the digits are the report's).
export function grouped(amount) {
  const neg = amount.startsWith("-");
  const [whole, frac] = amount.replace(/^[-+]/, "").split(".");
  const g = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return `${neg ? "−" : ""}${g}${frac != null ? `.${frac}` : ""}`;
}
