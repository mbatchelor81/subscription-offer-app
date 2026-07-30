import RootLayout, { metadata } from "../app/layout";

describe("root layout", () => {
  it("declares the document metadata used for the demo", () => {
    expect(metadata).toEqual({
      title: "Subscriber Offer Decisioning",
      description: "Demo UI for the offer decision service",
    });
  });

  it("renders an English document that wraps the page content", () => {
    const tree = RootLayout({ children: <main>page content</main> });

    expect(tree.type).toBe("html");
    expect(tree.props.lang).toBe("en");

    const body = tree.props.children.find((child) => child.type === "body");
    expect(body.props.children).toEqual(<main>page content</main>);
  });
});
