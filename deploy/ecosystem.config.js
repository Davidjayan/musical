// pm2 process definition for Musical.
//
//   pm2 start deploy/ecosystem.config.js
//   pm2 save
//
// Configuration and secrets live in /var/www/musical/.env, which
// deploy/start-production.sh loads. Nothing sensitive belongs in this file.

module.exports = {
  apps: [
    {
      name: 'musical',
      cwd: '/var/www/musical',
      script: './deploy/start-production.sh',
      interpreter: 'bash',

      instances: 1,          // see start-production.sh: one worker, by design
      autorestart: true,
      max_restarts: 10,
      min_uptime: '30s',     // model load takes a few seconds on boot

      // Well above the ~640 MB steady state, and above the peak for a
      // 15-minute upload cap (~640 + 75 x 15 = 1.8 GB). If you lower this,
      // lower MUSICAL_MAX_DURATION_MIN to match or long jobs get killed
      // partway through.
      max_memory_restart: '2200M',

      error_file: '/var/log/pm2/musical.error.log',
      out_file: '/var/log/pm2/musical.out.log',
      merge_logs: true,
      time: true,
    },
  ],
};
