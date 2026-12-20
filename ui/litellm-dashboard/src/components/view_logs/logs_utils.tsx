import moment from "@/lib/datetime";

// Add this function to format the time range display
export const getTimeRangeDisplay = (
  isCustomDate: boolean,
  startTime: string,
  endTime: string,
  t: (key: string) => string = (key: string) => key.replace(/^ui\./, ""),
) => {
  if (isCustomDate) {
    return `${moment(startTime).format("MMM D, h:mm A")} - ${moment(endTime).format("MMM D, h:mm A")}`;
  }

  const now = moment();
  const start = moment(startTime);
  const diffMinutes = now.diff(start, "minutes");

  // Use exact ranges to prevent drift
  if (diffMinutes >= 0 && diffMinutes < 2) return t("ui.Last 1 Minute");
  if (diffMinutes >= 2 && diffMinutes < 16) return t("ui.Last 15 Minutes");
  if (diffMinutes >= 16 && diffMinutes < 61) return t("ui.Last Hour");

  const diffHours = now.diff(start, "hours");
  if (diffHours >= 1 && diffHours < 5) return t("ui.Last 4 Hours");
  if (diffHours >= 5 && diffHours < 25) return t("ui.Last 24 Hours");
  if (diffHours >= 25 && diffHours < 169) return t("ui.Last 7 Days");
  return `${start.format("MMM D")} - ${now.format("MMM D")}`;
};
