import type {ReactNode} from 'react';
import {base} from '../types.js';
import {Check, X} from 'lucide-react';

const lifecycle = [
  ['/review requested', 'A permitted user comments /review on a pull request.'],
  ['Commits pinned', 'The base and head commits are checked and recorded.'],
  ['Code reviewed', 'The model reads the change and records findings; it cannot write to GitHub.'],
  ['Review published', 'A separate publisher rechecks the commits and posts the findings.'],
] as const;

const setupSteps = [
  ['Register the GitHub App', 'The deployment needs its ID, webhook secret, and key at startup.'],
  ['Deploy the service', 'Compose, Dokploy, Coolify, Portainer, or Kubernetes (Helm).'],
  [
    'Install and approve the App',
    'Enable each repository, or approve with automatic activation so its first command enables it.',
  ],
  ['Run /review', 'Comment on an open pull request from the same repository.'],
] as const;

const tasks = [
  {
    name: 'Reviewing a pull request',
    description: 'Who can ask, what to comment, and what gets published.',
    label: 'Request a review',
    to: '/docs/getting-started#4-request-a-review',
  },
  {
    name: 'Maintaining a repository',
    description: 'Give the reviewer instructions and record design decisions.',
    label: 'Repository context',
    to: '/docs/repository-context',
  },
  {
    name: 'Operating the platform',
    description: 'Deploy, configure, observe, recover, back up, and update the service.',
    label: 'Operations',
    to: '/docs/operations',
  },
  {
    name: 'Assessing security or architecture',
    description: 'Inspect trust boundaries, data handling, and current capabilities.',
    label: 'Security model',
    to: '/docs/security',
  },
] as const;

function Home(): ReactNode {
  return (
    <main id="main-content" className="landing">
      <section aria-labelledby="home-title">
        <div className="container">
          <div className="hero">
            <div>
              <h1 id="home-title" className="title">
                Review pull requests against the exact code that changed.
              </h1>
              <p className="summary">
                Review Agent is a self-hosted advisory reviewer for GitHub. It
                pins the base and head commits, analyzes the diff through
                bounded read tools, and publishes evidence-backed findings
                without giving the model GitHub write access.
              </p>
              <div className="actions">
                <a className="primaryAction" href={base + '/docs/getting-started'}>
                  Run the first review
                </a>
                <a className="secondaryAction" href={base + '/docs/example-review'}>
                  See an example review
                </a>
              </div>
            </div>
            <aside className="artifact" aria-label="Sanitized example review">
              <p className="artifactHead">Example review</p>
              <div className="artifactMeta">
                <span>Pull request #123</span>
                <code>/review</code>
              </div>
              <div className="artifactMeta">
                <span>
                  head <code>a1b2c3d</code>
                </span>
                <span className="severity">Medium (P2)</span>
              </div>
              <div className="artifactBody">
                <p className="artifactTitle">
                  F1 · Retry delay uses milliseconds as seconds
                </p>
                <p className="artifactPath">
                  <code>src/jobs/retry.py:87</code> · correctness
                </p>
                <p className="artifactText">
                  The setting is documented in milliseconds, but the changed
                  scheduler call passes it to an API that waits in seconds.
                </p>
              </div>
              <p className="artifactStatus">Published</p>
            </aside>
          </div>
        </div>
      </section>

      <section aria-labelledby="lifecycle-title">
        <div className="container">
          <h2 id="lifecycle-title" className="sectionTitle">
            From /review to published findings
          </h2>
          <ol className="lifecycle">
            {lifecycle.map(([name, description]) => (
              <li key={name}>
                <span>{name}</span>
                <small>{description}</small>
              </li>
            ))}
          </ol>
          <p className="lifecycleReturn">
            To review a fix, push it and comment /review again.
          </p>
        </div>
      </section>

      <section className="band" aria-labelledby="setup-title">
        <div className="container">
          <h2 id="setup-title" className="sectionTitle">
            Set up the reviewer
          </h2>
          <div className="setup">
            <div>
              <p className="setupNote">
                One deployment serves many repositories, and they need no
                workflow, secret, or local setup.
              </p>
              <p className="setupLinks">
                <a href={base + '/docs/getting-started'}>Getting started</a>
                <a href={base + '/docs/deployment'}>Deployment guide</a>
              </p>
            </div>
            <ol className="setupSteps">
              {setupSteps.map(([name, description]) => (
                <li key={name}>
                  <span>{name}</span>
                  <small>{description}</small>
                </li>
              ))}
            </ol>
          </div>
        </div>
      </section>

      <section aria-labelledby="tasks-title">
        <div className="container">
          <h2 id="tasks-title" className="sectionTitle">
            Find the guide for your task
          </h2>
          <div className="taskList">
            {tasks.map((task) => (
              <div className="task" key={task.name}>
                <span className="taskName">{task.name}</span>
                <p className="taskDescription">{task.description}</p>
                <a href={base + task.to}>{task.label}</a>
              </div>
            ))}
          </div>
        </div>
      </section>

      <section className="band" aria-labelledby="boundaries-title">
        <div className="container">
          <h2 id="boundaries-title" className="sectionTitle">
            Operating boundaries
          </h2>
          <p className="boundariesLead">
            The model proposes findings. Application code owns identity,
            state, authorization, and publication.
          </p>
          <div className="boundaries">
            <div className="does">
              <h3>The reviewer does</h3>
              <ul>
                <li>
                  <Check size={16} strokeWidth={2.5} aria-hidden="true" />
                  <span>Review one exact base-to-head snapshot.</span>
                </li>
                <li>
                  <Check size={16} strokeWidth={2.5} aria-hidden="true" />
                  <span>
                    Preserve findings, coverage, publication state, and human
                    feedback.
                  </span>
                </li>
                <li>
                  <Check size={16} strokeWidth={2.5} aria-hidden="true" />
                  <span>Publish through deterministic application code.</span>
                </li>
              </ul>
            </div>
            <div className="doesNot">
              <h3>The reviewer does not</h3>
              <ul>
                <li>
                  <X size={16} strokeWidth={2.5} aria-hidden="true" />
                  <span>Execute contributor code through a general shell.</span>
                </li>
                <li>
                  <X size={16} strokeWidth={2.5} aria-hidden="true" />
                  <span>Treat pull-request text as trusted instructions.</span>
                </li>
                <li>
                  <X size={16} strokeWidth={2.5} aria-hidden="true" />
                  <span>Receive arbitrary GitHub write access.</span>
                </li>
              </ul>
            </div>
          </div>
        </div>
      </section>
    </main>
  );
}

export default Home;
