import { useEffect, useState, useCallback } from "react";
import { toast } from "sonner";
import { Link } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { CheckCircle2, ClipboardList, Pencil } from "lucide-react";
import apiV2, { formatApiError } from "@/lib/apiV2";
import { localDateStr } from "@/lib/dates";
import { AuthShell } from "@/components/platform/AuthShell";
import { CheckInForm } from "@/components/platform/CheckInForm";
import { CheckInHistory } from "@/components/platform/CheckInHistory";
import { ExportButtons } from "@/components/platform/ExportButtons";
import { StatsView } from "@/components/platform/StatsView";
import { Button } from "@/components/ui/button";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";


export default function IndividualCheckIn() {
  const { t } = useTranslation();
  const [checkins, setCheckins] = useState(null); // null = loading
  const [serverToday, setServerToday] = useState(null); // the server's idea of "today" - what its once-a-day rule uses
  const [editing, setEditing] = useState(null); // checkin being edited, or null

  const load = useCallback(async () => {
    try {
      const res = await apiV2.get("/checkin/mine");
      setCheckins(res.data.checkins);
      setServerToday(res.data.today || null);
    } catch (err) {
      toast.error(formatApiError(err?.response?.data?.detail));
      setCheckins([]);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const today = checkins?.find((c) => c.date === (serverToday || localDateStr()));

  const handleSubmit = async (payload) => {
    try {
      if (editing) {
        await apiV2.patch(`/checkin/${editing.id}`, payload);
        toast.success("✓");
        setEditing(null);
      } else {
        await apiV2.post("/checkin", payload);
        toast.success("✓");
      }
      await load();
    } catch (err) {
      toast.error(formatApiError(err?.response?.data?.detail));
    }
  };

  const handleDelete = async (id) => {
    try {
      await apiV2.delete(`/checkin/${id}`);
      if (editing?.id === id) setEditing(null);
      await load();
    } catch (err) {
      toast.error(formatApiError(err?.response?.data?.detail));
    }
  };

  return (
    <AuthShell icon={ClipboardList} title={t("individualCheckIn.title")} subtitle={t("individualCheckIn.subtitle")} exitConfirm maxWidth="max-w-xl">
      <Tabs defaultValue="checkin">
        <TabsList className="mb-6 grid w-full grid-cols-2">
          <TabsTrigger value="checkin" data-testid="ind-tab-checkin">{t("teamHub.checkInTab")}</TabsTrigger>
          <TabsTrigger value="stats" data-testid="ind-tab-stats">{t("teamHub.statsTab")}</TabsTrigger>
        </TabsList>

        <TabsContent value="checkin">
          <div className="space-y-8">
            {checkins === null ? (
              <div className="grid place-items-center py-10">
                <div className="h-8 w-8 animate-spin rounded-full border-2 border-primary border-t-transparent" />
              </div>
            ) : editing ? (
              <CheckInForm onSubmit={handleSubmit} initial={editing} submitLabel={t("checkIn.saveChanges")} />
            ) : today ? (
              <div className="rounded-2xl border border-emerald-500/30 bg-emerald-500/10 p-6 text-center">
                <CheckCircle2 className="mx-auto mb-2 h-8 w-8 text-emerald-500" />
                <p className="font-bold">{t("individualCheckIn.doneTitle")}</p>
                <p className="mt-1 text-sm text-muted-foreground">{t("individualCheckIn.doneSubtitle")}</p>
                <Button variant="outline" size="sm" className="mt-4 gap-1.5" onClick={() => setEditing(today)} data-testid="edit-today-checkin">
                  <Pencil className="h-3.5 w-3.5" /> {t("individualCheckIn.editToday")}
                </Button>
              </div>
            ) : (
              <CheckInForm onSubmit={handleSubmit} />
            )}

            <div>
              <div className="mb-3 flex items-center justify-between gap-2">
                <h3 className="text-sm font-bold uppercase tracking-wide text-muted-foreground">{t("history.title")}</h3>
                {checkins?.length > 0 && (
                  <ExportButtons pdfUrl="/checkin/export/pdf" filename="my-checkin-history" showDaysFilter />
                )}
              </div>
              <CheckInHistory
                checkins={checkins || []}
                onEdit={(c) => setEditing(c)}
                onDelete={handleDelete}
              />
            </div>
          </div>
        </TabsContent>

        <TabsContent value="stats">
          <StatsView endpoint="/stats/mine">
            <div className="flex justify-end">
              <ExportButtons pdfUrl="/checkin/export/pdf" filename="my-report" showDaysFilter />
            </div>
          </StatsView>
        </TabsContent>
      </Tabs>
      <div className="mt-8 text-center">
        <Link to="/delete-account?role=athlete" className="text-xs text-muted-foreground underline-offset-2 hover:text-destructive hover:underline" data-testid="delete-account-link">
          {t("deleteAccount.link")}
        </Link>
      </div>
    </AuthShell>
  );
}
