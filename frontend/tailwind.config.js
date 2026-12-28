/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{js,ts,jsx,tsx}"],
  theme: {
    extend: {
      colors: {
        ink: "#0B1120",
        panel: "#111827",
        line: "#1F2937",
        teal: {
          400: "#2DD4BF",
          500: "#14B8A6",
        },
      },
    },
  },
  plugins: [],
}
