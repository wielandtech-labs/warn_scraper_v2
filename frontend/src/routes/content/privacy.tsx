import { ContentPage } from "./ContentPage";

export function PrivacyPage() {
  return (
    <ContentPage
      title="Privacy policy"
      docTitle="Privacy Policy — WARN Index"
      intro="How WARN Index collects, uses, and protects your information."
    >
      <p>
        <strong>Effective date:</strong> November 29, 2026
      </p>

      <h2>What we collect</h2>
      <p>
        WARN Index collects only what it needs to operate the service:
      </p>
      <ul>
        <li>
          <strong>Account information.</strong> If you create a free account, we
          store your email address and a hashed password. We never store
          plaintext passwords.
        </li>
        <li>
          <strong>Alert preferences.</strong> If you set up layoff alerts, we
          store the filters you choose so we can send matching notices to your
          email.
        </li>
        <li>
          <strong>API keys.</strong> If you request a free API key, we store
          the key and your email for rate-limit and abuse-prevention purposes.
        </li>
        <li>
          <strong>Server logs.</strong> Standard HTTP request logs (IP address,
          user agent, timestamp, requested URL) are retained for up to 14 days
          for debugging and abuse prevention, then deleted.
        </li>
      </ul>

      <h2>What we don&apos;t collect</h2>
      <ul>
        <li>No third-party analytics or tracking scripts.</li>
        <li>No advertising cookies or pixels.</li>
        <li>No sale or sharing of personal data with third parties.</li>
      </ul>

      <h2>How we use your data</h2>
      <ul>
        <li>To operate and improve the service (sending alerts, enforcing rate limits).</li>
        <li>To respond to support requests.</li>
        <li>To post aggregated, non-personal layoff data to our social media accounts (LinkedIn, Bluesky, X).</li>
      </ul>

      <h2>Third-party services</h2>
      <p>
        WARN Index uses the following external services:
      </p>
      <ul>
        <li>
          <strong>LinkedIn.</strong> We use the LinkedIn API to post layoff
          trend summaries to our organization page. No user data is shared with
          LinkedIn through this integration.
        </li>
        <li>
          <strong>GitHub.</strong> Our source code is hosted on GitHub. If you
          interact with us through GitHub issues, GitHub&apos;s own{" "}
          <a href="https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement">
            privacy statement
          </a>{" "}
          applies to that interaction.
        </li>
      </ul>

      <h2>Data retention</h2>
      <p>
        Account data is retained until you delete your account. Server logs are
        retained for 14 days. You can request deletion of your account and
        associated data at any time by emailing us.
      </p>

      <h2>Security</h2>
      <p>
        All traffic to warnindex.com is encrypted via TLS. Passwords are hashed
        with a modern key-derivation function. The application runs with
        least-privilege access controls.
      </p>

      <h2>Children&apos;s privacy</h2>
      <p>
        WARN Index is not directed at children under 13 and we do not knowingly
        collect personal information from children.
      </p>

      <h2>Changes</h2>
      <p>
        If we make material changes to this policy, we&apos;ll update the
        effective date above. Continued use of the service after a change
        constitutes acceptance.
      </p>

      <h2>Contact</h2>
      <p>
        Privacy questions:{" "}
        <a href="mailto:info@warnindex.com">info@warnindex.com</a>.
      </p>
    </ContentPage>
  );
}
