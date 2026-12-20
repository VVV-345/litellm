/** 本文件统一封装带 UTC、相对时间与自定义解析插件的 dayjs 实例，替代体积庞大的 moment。 */
import dayjs, { type ManipulateType } from "dayjs";
import customParseFormat from "dayjs/plugin/customParseFormat";
import relativeTime from "dayjs/plugin/relativeTime";
import utc from "dayjs/plugin/utc";

dayjs.extend(utc);
dayjs.extend(relativeTime);
dayjs.extend(customParseFormat);

export type DateUnit = ManipulateType;
export type DateInstance = dayjs.Dayjs;
export default dayjs;
