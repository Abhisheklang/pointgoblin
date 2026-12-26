export interface Participant {
  id: string;
  name: string;
  is_host: boolean;
}

export interface StoryItem {
  id: string;
  title: string;
  status: "pending" | "active" | "revealed" | "done";
}

export interface VoteResult {
  id: string;
  name: string;
  value: string;
}

export interface RoundResults {
  votes: VoteResult[];
  average: number | null;
  agreement: number | null;
}

export interface RoundState {
  story_id: string;
  revealed: boolean;
  voted: string[];
  vote_count: number;
  results: RoundResults | null;
}

export interface RoomState {
  type: "state";
  room: { code: string; name: string; host_name: string | null };
  deck: string[];
  participants: Participant[];
  stories: StoryItem[];
  round: RoundState | null;
}

export interface YouMessage {
  type: "you";
  id: string;
  name: string;
  is_host: boolean;
  /** The server may include my current vote so a refresh restores it (B10). */
  my_vote?: string | null;
  story_id?: string | null;
}

export interface ErrorMessage {
  type: "error";
  code: string;
  message: string;
}

export interface PongMessage {
  type: "pong";
}

export interface AckMessage {
  type: "ack";
  action?: string;
}

export type SocketMessage = RoomState | YouMessage | ErrorMessage | PongMessage | AckMessage;

export interface Session {
  token: string;
  name: string;
  code: string;
  isHostAccount: boolean;
}
