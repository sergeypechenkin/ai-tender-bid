// Single status-to-colour mapping (RRGGBB). Must equal STATUS_COLOURS in src/shared/schemas.py;
// tests/unit/test_webapp_frontend.py enforces this.
export const STATUS_COLOURS = {
  extracted: "C6EFCE",
  suggested: "BDD7EE",
  profile: "D9D9D9",
  vta: "FFC000",
  vtc: "FFC000",
  not_specified: "FFFF99",
  conflict: "FF9999",
  manufacturer_decision: "F4B183",
} as const;

export type Status = keyof typeof STATUS_COLOURS;

export const STATUS_MEANINGS: Record<Status, string> = {
  extracted: "Found in the documents; verbatim quote and location given",
  suggested: "From the Manufacturer catalog; catalog reference given",
  profile: "Static Manufacturer company data",
  vta: "Contractor asks the Manufacturer to advise",
  vtc: "To be confirmed",
  not_specified: "Not found; this is a valid result",
  conflict: "Documents disagree; all candidates and sources listed",
  manufacturer_decision: "A Manufacturer person must decide",
};
