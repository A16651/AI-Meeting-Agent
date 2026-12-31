'use client';

export default function RegisterPage() {
  return (
    <div style={{
      display: 'flex',
      height: '100vh',
      width: '100vw',
      alignItems: 'center',
      justifyContent: 'center',
      background: 'var(--bg-primary)',
      color: 'var(--text-primary)',
      padding: '24px',
      textAlign: 'center',
    }}>
      <p style={{ fontSize: '16px', fontWeight: 500, color: 'var(--text-secondary)' }}>
        Please access Meeting Agent through PocketMate.
      </p>
    </div>
  );
}
