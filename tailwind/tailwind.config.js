// Tailwind v3 config. The templates carried no inline `tailwind.config`
// customization, so this is the stock theme.
module.exports = {
  content: [
    '../glidepath_app/templates/**/*.html',
    '../glidepath_app/static/**/*.js',
  ],
  // Every class name in the templates and JS is a complete literal string, so
  // the scanner finds them all. List here any class that code ever builds by
  // string concatenation.
  safelist: [],
  theme: { extend: {} },
  plugins: [],
};
