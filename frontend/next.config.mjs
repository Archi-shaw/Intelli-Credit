/** @type {import('next').NextConfig} */
// FastAPI base URL. On Vercel set NEXT_PUBLIC_API_BASE_URL to the backend project's URL
// (e.g. https://intelli-credit-api.vercel.app). BACKEND_URL is the older name used by Docker Compose.
const backend = (process.env.NEXT_PUBLIC_API_BASE_URL || process.env.BACKEND_URL || "http://127.0.0.1:8001").replace(/\/+$/, "");
if (process.env.VERCEL && !process.env.NEXT_PUBLIC_API_BASE_URL && !process.env.BACKEND_URL) {
  console.warn("NEXT_PUBLIC_API_BASE_URL is not set: /api requests cannot reach the FastAPI backend.");
}

const nextConfig = {
  // A separate dist dir lets the E2E production build run alongside `next dev`.
  distDir: process.env.NEXT_DIST_DIR || ".next",
  // Standalone output is for the Docker image; Vercel builds Next.js natively.
  output: process.env.VERCEL ? undefined : "standalone",
  poweredByHeader: false,
  reactStrictMode: true,
  // The browser only ever talks to this origin; API calls are proxied (a Vercel external rewrite) so the session
  // cookie stays first-party: the frontend and backend *.vercel.app hosts are different sites, and browsers block
  // third-party cookies. Long serverless job steps stream a byte every 15 s to stay inside the proxy timeout.
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${backend}/api/:path*` }];
  },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Frame-Options", value: "SAMEORIGIN" },
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "Referrer-Policy", value: "same-origin" },
          { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
        ],
      },
    ];
  },
};

export default nextConfig;
