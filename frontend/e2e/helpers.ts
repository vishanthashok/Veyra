import { type Page, expect } from "@playwright/test";

export const DEMO = { email: "demo@veyra.local", password: process.env.VEYRA_DEMO_PASSWORD ?? "veyra-demo-2026" };
export const DEMO_PREPARER = {
  email: "preparer@veyra.local",
  password: process.env.VEYRA_DEMO_PASSWORD ?? "veyra-demo-2026",
};

export async function signInAs(page: Page, creds: { email: string; password: string }) {
  await page.goto("/login");
  await page.getByLabel("Work email").fill(creds.email);
  await page.getByLabel("Password").fill(creds.password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "Overview", level: 1 })).toBeVisible();
}

export async function signIn(page: Page) {
  await signInAs(page, DEMO);
}

export async function signInAsPreparer(page: Page) {
  await signInAs(page, DEMO_PREPARER);
}
