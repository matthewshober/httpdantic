# Security policy

## Supported versions

httpdantic is in alpha, so only the latest release gets security fixes.

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's [private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability): open the repository's **Security** tab and choose **Report a vulnerability**. Don't open a public issue or pull request for it.

Include what an attacker can do, the affected versions, and the smallest example that reproduces it. You'll get a reply within a week, and we'll agree on when to publish once a fix is released.

Problems in httpcore2, h11, h2, truststore or Pydantic belong with those projects, unless httpdantic uses them in a way that makes them exploitable.
