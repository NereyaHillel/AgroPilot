import { expect, test } from "@playwright/test";

test("a grower opens North block and reads today's recommendation", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Your plots" })).toBeVisible();

  await page.getByRole("link", { name: /North block/ }).click();
  await expect(page.getByRole("heading", { name: "North block" })).toBeVisible();

  // The page asks before it plans; there is no default soil state.
  await page.getByRole("link", { name: "Wet" }).click();

  const today = page.getByRole("heading", { name: /^(Water for\s*\d+ (minutes?|h( \d+ min)?)|No irrigation\s*today)$/ });
  await expect(today).toBeVisible();
  await expect(page.getByRole("heading", { name: "Next 7 days" })).toBeVisible();
});
