import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import Home from "../app/page";

const OFFER_ENDPOINT = "http://localhost:8000/api/v1/offer";

const SUCCESS_RESPONSE = {
  subscriber_id: "SUB-10421",
  recommended_offer: "Loyalty Retention Credit",
  discount_pct: 20,
  explanation: "High churn risk on a long-tenured premium subscriber.",
  ai_explanation: "You have been with us for three years, so here is 20% off.",
};

function mockJsonResponse(body, { ok = true, status = 200 } = {}) {
  return { ok, status, json: async () => body };
}

async function fillForm(user, { id = "SUB-1", tenure = "12", spend = "50", risk = "0.4" } = {}) {
  await user.type(screen.getByLabelText("Subscriber ID"), id);
  await user.type(screen.getByLabelText("Tenure (months)"), tenure);
  await user.type(screen.getByLabelText("Avg Monthly Spend ($)"), spend);
  await user.type(screen.getByLabelText("Churn Risk (0 – 1)"), risk);
}

const submitButton = () => screen.getByRole("button", { name: /decide offer|evaluating/i });

beforeEach(() => {
  global.fetch = jest.fn();
});

afterEach(() => {
  jest.resetAllMocks();
  delete global.fetch;
});

describe("scenario quick-fill", () => {
  const scenarios = [
    ["High-Value at Risk", { id: "SUB-10421", tenure: "36", spend: "120", risk: "0.82", plan: "Premium" }],
    ["Budget Churner", { id: "SUB-29087", tenure: "8", spend: "35", risk: "0.75", plan: "Basic" }],
    ["Loyal Low-Spender", { id: "SUB-55310", tenure: "48", spend: "30", risk: "0.2", plan: "Standard" }],
    ["New Subscriber", { id: "SUB-88214", tenure: "2", spend: "55", risk: "0.3", plan: "Basic" }],
    ["Stable Premium", { id: "SUB-40072", tenure: "18", spend: "95", risk: "0.15", plan: "Unlimited" }],
  ];

  it.each(scenarios)("%s populates the form with its subscriber profile", async (label, expected) => {
    const user = userEvent.setup();
    render(<Home />);

    await user.click(screen.getByRole("button", { name: label }));

    expect(screen.getByLabelText("Subscriber ID")).toHaveValue(expected.id);
    expect(screen.getByLabelText("Tenure (months)")).toHaveValue(Number(expected.tenure));
    expect(screen.getByLabelText("Avg Monthly Spend ($)")).toHaveValue(Number(expected.spend));
    expect(screen.getByLabelText("Churn Risk (0 – 1)")).toHaveValue(Number(expected.risk));
    expect(screen.getByLabelText("Current Plan")).toHaveValue(expected.plan);
  });

  it("clears a previously rendered result", async () => {
    const user = userEvent.setup();
    global.fetch.mockResolvedValue(mockJsonResponse(SUCCESS_RESPONSE));
    render(<Home />);

    await fillForm(user);
    await user.click(submitButton());
    expect(await screen.findByText(SUCCESS_RESPONSE.recommended_offer)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "New Subscriber" }));

    expect(screen.queryByText(SUCCESS_RESPONSE.recommended_offer)).not.toBeInTheDocument();
  });
});

describe("submitting the form", () => {
  it("posts numeric attributes to the offer endpoint", async () => {
    const user = userEvent.setup();
    global.fetch.mockResolvedValue(mockJsonResponse(SUCCESS_RESPONSE));
    render(<Home />);

    await user.click(screen.getByRole("button", { name: "High-Value at Risk" }));
    await user.click(submitButton());

    await waitFor(() => expect(global.fetch).toHaveBeenCalledTimes(1));
    const [url, options] = global.fetch.mock.calls[0];
    expect(url).toBe(OFFER_ENDPOINT);
    expect(options.method).toBe("POST");
    expect(options.headers).toEqual({ "Content-Type": "application/json" });
    expect(JSON.parse(options.body)).toEqual({
      subscriber_id: "SUB-10421",
      tenure_months: 36,
      avg_monthly_spend: 120,
      churn_risk: 0.82,
      current_plan: "Premium",
    });
  });

  it("does not call the API while required fields are empty", async () => {
    const user = userEvent.setup();
    render(<Home />);

    await user.click(submitButton());

    expect(global.fetch).not.toHaveBeenCalled();
  });

  it("disables the submit button and shows progress while the request is in flight", async () => {
    const user = userEvent.setup();
    let resolveFetch;
    global.fetch.mockReturnValue(new Promise((resolve) => {
      resolveFetch = resolve;
    }));
    render(<Home />);

    await fillForm(user);
    await user.click(submitButton());

    const pending = await screen.findByRole("button", { name: /evaluating/i });
    expect(pending).toBeDisabled();

    resolveFetch(mockJsonResponse(SUCCESS_RESPONSE));

    expect(await screen.findByRole("button", { name: "Decide Offer" })).toBeEnabled();
  });
});

describe("rendering the recommendation", () => {
  it("shows the offer, discount and both explanations", async () => {
    const user = userEvent.setup();
    global.fetch.mockResolvedValue(mockJsonResponse(SUCCESS_RESPONSE));
    render(<Home />);

    await fillForm(user);
    await user.click(submitButton());

    expect(await screen.findByText(SUCCESS_RESPONSE.recommended_offer)).toBeInTheDocument();
    expect(screen.getByText("20% off")).toBeInTheDocument();
    expect(screen.getByText("20%")).toBeInTheDocument();
    expect(screen.getByText(SUCCESS_RESPONSE.subscriber_id)).toBeInTheDocument();
    expect(screen.getByText(SUCCESS_RESPONSE.explanation)).toBeInTheDocument();
    expect(screen.getByText(SUCCESS_RESPONSE.ai_explanation)).toBeInTheDocument();
  });

  it("omits the discount badge and AI section for a zero-discount, policy-only offer", async () => {
    const user = userEvent.setup();
    global.fetch.mockResolvedValue(
      mockJsonResponse({
        subscriber_id: "SUB-88214",
        recommended_offer: "No Offer",
        discount_pct: 0,
        explanation: "Low churn risk; retention spend is not justified.",
      }),
    );
    render(<Home />);

    await fillForm(user);
    await user.click(submitButton());

    expect(await screen.findByText("No Offer")).toBeInTheDocument();
    expect(screen.queryByText(/% off/)).not.toBeInTheDocument();
    expect(screen.queryByText("AI-Enhanced Explanation")).not.toBeInTheDocument();
    expect(screen.getByText("Low churn risk; retention spend is not justified.")).toBeInTheDocument();
  });

  it("toggles the raw JSON response", async () => {
    const user = userEvent.setup();
    global.fetch.mockResolvedValue(mockJsonResponse(SUCCESS_RESPONSE));
    render(<Home />);

    await fillForm(user);
    await user.click(submitButton());

    const toggle = await screen.findByRole("button", { name: /raw json response/i });
    expect(screen.queryByText(/"recommended_offer"/)).not.toBeInTheDocument();

    await user.click(toggle);
    expect(screen.getByText(/"recommended_offer": "Loyalty Retention Credit"/)).toBeInTheDocument();

    await user.click(toggle);
    expect(screen.queryByText(/"recommended_offer"/)).not.toBeInTheDocument();
  });
});

describe("failure handling", () => {
  it("surfaces the validation message returned by the API", async () => {
    const user = userEvent.setup();
    global.fetch.mockResolvedValue(
      mockJsonResponse(
        { detail: [{ msg: "churn_risk must be between 0 and 1" }] },
        { ok: false, status: 422 },
      ),
    );
    render(<Home />);

    await fillForm(user);
    await user.click(submitButton());

    expect(await screen.findByText("churn_risk must be between 0 and 1")).toBeInTheDocument();
    expect(screen.queryByText(SUCCESS_RESPONSE.recommended_offer)).not.toBeInTheDocument();
  });

  it("falls back to the status code when the error body is not JSON", async () => {
    const user = userEvent.setup();
    global.fetch.mockResolvedValue({
      ok: false,
      status: 500,
      json: async () => {
        throw new Error("Unexpected token < in JSON");
      },
    });
    render(<Home />);

    await fillForm(user);
    await user.click(submitButton());

    expect(await screen.findByText("Request failed (500)")).toBeInTheDocument();
  });

  it("shows the network error message and re-enables the form", async () => {
    const user = userEvent.setup();
    global.fetch.mockRejectedValue(new TypeError("Failed to fetch"));
    render(<Home />);

    await fillForm(user);
    await user.click(submitButton());

    expect(await screen.findByText("Failed to fetch")).toBeInTheDocument();
    expect(submitButton()).toBeEnabled();
  });

  it("clears a previous error once a later request succeeds", async () => {
    const user = userEvent.setup();
    global.fetch.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    global.fetch.mockResolvedValueOnce(mockJsonResponse(SUCCESS_RESPONSE));
    render(<Home />);

    await fillForm(user);
    await user.click(submitButton());
    expect(await screen.findByText("Failed to fetch")).toBeInTheDocument();

    await user.click(submitButton());

    expect(await screen.findByText(SUCCESS_RESPONSE.recommended_offer)).toBeInTheDocument();
    expect(screen.queryByText("Failed to fetch")).not.toBeInTheDocument();
  });
});
