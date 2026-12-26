import { Component, type ErrorInfo, type ReactNode } from "react";

interface ErrorBoundaryProps {
  children: ReactNode;
  onResetSession: () => void;
}

interface ErrorBoundaryState {
  failed: boolean;
}

// Last line of defence: a render fault shows a recovery screen with a
// reload and a leave action instead of a blank page (B4).
export default class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { failed: false };

  static getDerivedStateFromError(): ErrorBoundaryState {
    return { failed: true };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("PointGoblin render error", error, info.componentStack);
  }

  render() {
    if (!this.state.failed) {
      return this.props.children;
    }
    return (
      <main className="mx-auto flex min-h-dvh w-full max-w-2xl flex-col items-start justify-center gap-4 px-4 py-10 sm:px-6">
        <p className="pg-kicker text-brassdeep">Something broke</p>
        <h1 className="font-display text-title font-black break-words">
          This screen hit an unexpected error.
        </h1>
        <p className="max-w-md text-body text-inksoft">
          Reloading usually fixes it. If it keeps happening, leave the saved room and join again
          with the room code.
        </p>
        <div className="flex flex-wrap gap-3">
          <button
            type="button"
            onClick={() => window.location.reload()}
            className="pg-btn pg-print-sm min-h-11 bg-evergreen px-4 py-2.5 font-semibold text-paper hover:bg-felt"
          >
            Reload
          </button>
          <button
            type="button"
            onClick={() => {
              this.props.onResetSession();
              this.setState({ failed: false });
            }}
            className="pg-btn pg-print-sm min-h-11 bg-paper px-4 py-2.5 font-semibold text-ink hover:bg-parchment"
          >
            Leave the saved room
          </button>
        </div>
      </main>
    );
  }
}
