import { useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { useTranslation } from "react-i18next";
import { ArrowLeft, CheckCircle2, Trash2 } from "lucide-react";
import apiV2, { formatApiError } from "@/lib/apiV2";
import { usePlatformAuth } from "@/context/PlatformAuthContext";
import { homeFor } from "@/lib/navHistory";
import { LanguageSwitcher } from "@/components/LanguageSwitcher";
import { ThemeToggle } from "@/components/ThemeToggle";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

/** Permanent account deletion. Google Play requires this both inside the app AND on a public web page, so this one
 *  page (/delete-account) is the target of both: the in-app "Delete my account" links and the URL given to Play Console. */
export default function DeleteAccount() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const { role: authRole, user, logout } = usePlatformAuth();
  const loggedIn = !!user && ["athlete", "admin"].includes(authRole);
  const [role, setRole] = useState(["athlete", "admin"].includes(params.get("role")) ? params.get("role") : loggedIn ? authRole : "athlete");
  const [email, setEmail] = useState(loggedIn ? user.email || "" : "");
  const [password, setPassword] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(null);

  const submit = async (e) => {
    e.preventDefault();
    if (!confirmed) return toast.error(t("deleteAccount.needConfirm"));
    setBusy(true);
    try {
      const res = await apiV2.post("/auth/delete-account", { role, email: email.trim().toLowerCase(), password });
      if (loggedIn && email.trim().toLowerCase() === (user.email || "").toLowerCase()) logout(); // their own session is now meaningless
      setDone({ role, ...res.data });
    } catch (err) {
      toast.error(formatApiError(err?.response?.data?.detail));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="min-h-screen bg-background px-4 py-10">
      <div className="mx-auto max-w-lg space-y-6">
        <div className="flex items-center justify-between">
          <Link to={loggedIn ? homeFor(authRole) : "/"} className="flex items-center gap-1.5 text-sm text-muted-foreground hover:text-primary" data-testid="delete-back-link">
            <ArrowLeft className="h-4 w-4" /> {t("common.back")}
          </Link>
          <div className="flex items-center gap-1"><LanguageSwitcher /><ThemeToggle /></div>
        </div>

        {done ? (
          <div className="space-y-4 rounded-2xl border border-border bg-card p-6 text-center" data-testid="delete-success">
            <CheckCircle2 className="mx-auto h-10 w-10 text-emerald-500" />
            <h1 className="text-2xl font-black tracking-tight">{t("deleteAccount.successTitle")}</h1>
            <p className="text-sm text-muted-foreground">
              {done.role === "admin" ? t("deleteAccount.successCoach", { deleted: done.teams_deleted, kept: done.teams_kept }) : t("deleteAccount.successAthlete")}
            </p>
            <Button onClick={() => navigate("/", { replace: true })} data-testid="delete-done-home">{t("deleteAccount.backHome")}</Button>
          </div>
        ) : (
          <>
            <div>
              <h1 className="text-3xl font-black tracking-tight">{t("deleteAccount.title")}</h1>
              <p className="mt-2 text-sm text-muted-foreground">{t("deleteAccount.intro")}</p>
            </div>

            <div className="space-y-2 rounded-xl border border-border bg-card p-4 text-sm">
              <p className="font-bold">{t("deleteAccount.whatTitle")}</p>
              <p className="text-muted-foreground" data-testid="delete-what">{role === "admin" ? t("deleteAccount.coachWhat") : t("deleteAccount.athleteWhat")}</p>
            </div>

            <form onSubmit={submit} className="space-y-4">
              <div className="space-y-1.5">
                <Label>{t("deleteAccount.roleLabel")}</Label>
                <div className="grid grid-cols-2 gap-2">
                  {["athlete", "admin"].map((r) => (
                    <button key={r} type="button" disabled={loggedIn} onClick={() => setRole(r)} data-testid={`delete-role-${r}`}
                      className={`rounded-lg border px-3 py-2 text-sm font-semibold transition-colors ${role === r ? "border-primary bg-primary/10 text-primary" : "border-border text-muted-foreground"} disabled:opacity-60`}>
                      {t(r === "admin" ? "deleteAccount.coach" : "deleteAccount.athlete")}
                    </button>
                  ))}
                </div>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="del-email">{t("athleteAuth.email")}</Label>
                <Input id="del-email" type="email" required value={email} onChange={(e) => setEmail(e.target.value)} readOnly={loggedIn} data-testid="delete-email" />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="del-pass">{t("athleteAuth.password")}</Label>
                <Input id="del-pass" type="password" required value={password} onChange={(e) => setPassword(e.target.value)} data-testid="delete-password" />
              </div>
              <label className="flex items-start gap-2 text-sm">
                <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} className="mt-1" data-testid="delete-confirm" />
                <span>{t("deleteAccount.confirm")}</span>
              </label>
              <Button type="submit" variant="destructive" size="lg" className="w-full gap-2" disabled={busy} data-testid="delete-submit">
                <Trash2 className="h-4 w-4" /> {busy ? t("deleteAccount.deleting") : t("deleteAccount.button")}
              </Button>
            </form>

            <div className="space-y-1 rounded-xl border border-dashed border-border p-4 text-sm">
              <p className="font-bold">{t("deleteAccount.playersTitle")}</p>
              <p className="text-muted-foreground">{t("deleteAccount.playersBody")}</p>
              <p className="text-muted-foreground">{t("deleteAccount.contact")} <a href="mailto:disharthjain98@gmail.com" className="font-semibold text-primary">disharthjain98@gmail.com</a></p>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
