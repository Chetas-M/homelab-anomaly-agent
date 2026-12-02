import { lazy, Suspense } from 'react';
import { BrowserRouter as Router, Routes, Route, Link } from 'react-router-dom';
import { Activity } from 'lucide-react';
import { LoadingState } from './components/States';

const FleetOverview = lazy(() => import('./pages/FleetOverview'));
const NodeDetail = lazy(() => import('./pages/NodeDetail'));
const DataQuality = lazy(() => import('./pages/DataQuality'));

function App() {
  return (
    <Router>
      <div className="container">
        <header className="header">
          <div className="header-title">
            <Activity className="text-accent" />
            <Link style={{ color: 'inherit', textDecoration: 'none' }} to="/">
              <strong>Home Lab Anomaly Agent</strong>
            </Link>
          </div>
          <div className="text-xs text-muted mono">
            v1.75
          </div>
        </header>

        <main>
          <Suspense fallback={<LoadingState message="Loading view..." />}>
            <Routes>
              <Route path="/" element={<FleetOverview />} />
              <Route path="/node/:nodeId" element={<NodeDetail />} />
              <Route path="/node/:nodeId/quality" element={<DataQuality />} />
            </Routes>
          </Suspense>
        </main>
      </div>
    </Router>
  );
}

export default App;
