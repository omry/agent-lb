import { z } from "zod";

const DashboardApiErrorDetailSchema = z.object({
  code: z.string(),
  message: z.string(),
});

const DashboardApiErrorSchema = z.object({
  error: DashboardApiErrorDetailSchema,
});

const OpenAIApiErrorDetailSchema = z.object({
  message: z.string().optional(),
  type: z.string().optional(),
  code: z.string().optional(),
  param: z.string().optional(),
});

const OpenAIApiErrorSchema = z.object({
  error: OpenAIApiErrorDetailSchema,
});

export const ApiErrorResponseSchema = z.union([
  DashboardApiErrorSchema,
  OpenAIApiErrorSchema,
]);
