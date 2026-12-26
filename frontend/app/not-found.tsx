import Link from "next/link";

export default function NotFound() {
  return (
    <div className="card">
      <div className="empty">
        <div className="strong" style={{ color: "var(--text-primary)" }}>Page not found</div>
        <Link href="/">Back to the dashboard</Link>
      </div>
    </div>
  );
}
