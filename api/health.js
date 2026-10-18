// Vercel Serverless Function: /api/health

export default function handler(req, res) {
    res.setHeader('Access-Control-Allow-Origin', '*');
    res.setHeader('Cache-Control', 'no-cache, no-store, must-revalidate');
    res.status(200).json({ status: 'ok', server: 'vercel', time: Date.now() });
}
