/** @type {import('next').NextConfig} */
const nextConfig = {
  async headers() {
    const pocketmateOrigin = process.env.POCKETMATE_ORIGIN || '*';
    const frameAncestors = pocketmateOrigin === '*' ? '*' : `'self' ${pocketmateOrigin}`;
    return [
      {
        source: '/:path*',
        headers: [
          {
            key: 'Content-Security-Policy',
            value: `frame-ancestors ${frameAncestors}`,
          },
        ],
      },
    ];
  },
  async rewrites() {
    const backendUrl = process.env.NEXT_PUBLIC_BACKEND_URL || 
      (process.env.NODE_ENV === 'production' ? 'http://backend:8000' : 'http://localhost:8000');
    return [
      {
        source: '/api/:path*',
        destination: `${backendUrl}/:path*`,
      },
    ];
  },
};

module.exports = nextConfig;
