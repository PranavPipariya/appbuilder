import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // The verifier's browser reaches the dev server as http://web:3000.
  allowedDevOrigins: ["web"],
  cacheComponents: true,
  partialPrefetching: true,
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
