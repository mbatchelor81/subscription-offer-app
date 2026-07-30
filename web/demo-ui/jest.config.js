const nextJest = require("next/jest");

// next/jest wires up the Next.js SWC transform, next.config.js, CSS module
// stubs and .env loading, so no separate Babel config is needed.
const createJestConfig = nextJest({ dir: "./" });

/** @type {import('jest').Config} */
const jestConfig = {
  testEnvironment: "jest-environment-jsdom",
  setupFilesAfterEnv: ["<rootDir>/jest.setup.js"],
  collectCoverageFrom: ["app/**/*.{js,jsx}"],
  coverageDirectory: "coverage",
  coverageReporters: ["text-summary", "lcov"],
};

module.exports = createJestConfig(jestConfig);
