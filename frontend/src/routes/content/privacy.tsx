import { ContentPage } from "./ContentPage";

export function PrivacyPage() {
  return (
    <ContentPage
      title="Privacy policy"
      docTitle="Privacy Policy — WARN Index"
      intro="How WARN Index collects, uses, and protects your information."
    >
      <p>
        <strong>Effective date:</strong> January 1, 2027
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
        <li>
          <strong>Questions.</strong> If you use <a href="/ask">Ask a question</a>,
          we send what you type to an AI provider to answer it (see
          &ldquo;Third-party services&rdquo; below). We don&apos;t store the
          question or the answer. We keep a record of when a question was asked,
          how long it took and what it cost, without who asked it.
        </li>
        <li>
          <strong>Visit statistics.</strong> Google Analytics counts visits to
          our pages and sets cookies to do so (see below).
        </li>
      </ul>

      <h2>What we don&apos;t collect</h2>
      <ul>
        <li>No advertising cookies or pixels.</li>
        <li>
          No sale of personal data, and no sharing of it beyond the services
          listed under &ldquo;Third-party services&rdquo; below.
        </li>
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
          <strong>Anthropic.</strong> Questions you ask on the{" "}
          <a href="/ask">Ask a question</a> page are answered by Claude, an AI
          model run by Anthropic. Anthropic receives the text of your question
          and the public records we look up for it, but not your IP address,
          email or account. It says that by default it{" "}
          <a href="https://privacy.claude.com/en/articles/7996866-how-long-do-you-store-my-organization-s-data">
            deletes this text within 30 days
          </a>
          , keeps it longer if it is flagged for misuse or the law requires it, and{" "}
          <a href="https://privacy.claude.com/en/articles/7996868-is-my-data-used-for-model-training">
            doesn&apos;t use it to train its models
          </a>
          . Please don&apos;t include personal details in a question.
        </li>
        <li>
          <strong>Google Analytics.</strong> Our pages load a Google script that
          tells Google which page you open, with your IP address and details of
          your browser and device. We use it to see how many people visit which
          pages. Questions you ask are not part of it. Google explains{" "}
          <a href="https://policies.google.com/technologies/partner-sites">
            how it uses this data
          </a>{" "}
          and offers a{" "}
          <a href="https://tools.google.com/dlpage/gaoptout">browser add-on to opt out</a>.
        </li>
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
