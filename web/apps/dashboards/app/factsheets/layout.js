// web/apps/dashboards/app/factsheets/layout.js
// ---------------------------------------------------------------------------
// Wrapper of the Factsheets module views. It loads the widgets our dashboards
// share (styles/widgets.css, where the builder's own rules live too) here and
// not in globals.css, which stays verbatim as it comes from upstream.
// ---------------------------------------------------------------------------
import '../styles/widgets.css';

export default function FactsheetsLayout({ children }) {
  return children;
}
