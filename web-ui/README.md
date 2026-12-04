# React + TypeScript + Vite

This template provides a minimal setup to get React working in Vite with HMR and some oxlint rules.

Currently, two official plugins are available:

- [@vitejs/plugin-react](https://github.com/vitejs/vite-plugin-react/blob/main/packages/plugin-react) uses [Oxc](https://oxc.rs)
- [@vitejs/plugin-react-swc](https://github.com/vitejs/vite-plugin-react/blob/main/packages/plugin-react-swc) uses [SWC](https://swc.rs/)

## React Compiler

The React Compiler is not enabled on this template because of its impact on dev & build performances. To add it, see [this documentation](https://react.dev/learn/react-compiler/installation).

## Expanding the oxlint configuration

Linting runs with [oxlint](https://oxc.rs/docs/guide/usage/linter.html). Run it with `npm run lint`, which executes `oxlint .` from this directory.

The configuration lives in `.oxlintrc.json` in this directory. The shipped config applies its rules through an override scoped to `**/*.{ts,tsx}`, with the `typescript` and `react` plugins and the `es2020` and `browser` environments, and it ignores `dist`. Most rules are set to `error`; three react rules stay at `warn`: `react/exhaustive-deps`, `react/incompatible-library`, and `react/unsupported-syntax`.

To extend the rules, edit the `rules` map of that override in `.oxlintrc.json`. Each entry maps a rule name to a severity (`"error"`, `"warn"`, or `"off"`), or to a `[severity, options]` pair:

```json
{
  "overrides": [
    {
      "files": ["**/*.{ts,tsx}"],
      "rules": {
        "no-unused-vars": "error",
        "react/only-export-components": [
          "error",
          { "allowConstantExport": true, "allowCompoundComponents": true }
        ]
      }
    }
  ]
}
```
