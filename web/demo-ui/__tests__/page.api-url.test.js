import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

// The API base URL is read when the module is first evaluated, so the
// environment has to be set before app/page is required. This lives in its own
// test file to keep the default-URL behaviour covered in page.test.js.
process.env.NEXT_PUBLIC_API_URL = "https://offers.example.com";

describe("configured API base URL", () => {
  it("posts to NEXT_PUBLIC_API_URL instead of localhost", async () => {
    const Home = require("../app/page").default;
    global.fetch = jest.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        subscriber_id: "SUB-1",
        recommended_offer: "No Offer",
        discount_pct: 0,
        explanation: "Low churn risk.",
      }),
    });

    const user = userEvent.setup();
    render(<Home />);

    await user.type(screen.getByLabelText("Subscriber ID"), "SUB-1");
    await user.type(screen.getByLabelText("Tenure (months)"), "12");
    await user.type(screen.getByLabelText("Avg Monthly Spend ($)"), "50");
    await user.type(screen.getByLabelText("Churn Risk (0 – 1)"), "0.4");
    await user.click(screen.getByRole("button", { name: "Decide Offer" }));

    await waitFor(() =>
      expect(global.fetch).toHaveBeenCalledWith(
        "https://offers.example.com/api/v1/offer",
        expect.objectContaining({ method: "POST" }),
      ),
    );

    delete global.fetch;
  });
});
