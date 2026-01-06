/**
 * APIClient - Handles all communication with the FastAPI backend
 * Supports streaming responses via NDJSON
 */

class APIClient {
    constructor(config) {
        this.baseUrl = config.apiUrl;
    }

    /**
     * Send a chat message and handle streaming response
     * @param {string} query - User's message
     * @param {string} sessionId - Current session ID
     * @param {function} onToken - Callback for each token received (content, node)
     * @param {function} onToolResult - Callback for tool results
     * @param {function} onComplete - Callback when stream completes
     * @param {function} onError - Callback for errors
     */
    async sendMessage(query, sessionId, callbacks) {
        const { onToken, onToolResult, onComplete, onError } = callbacks;

        try {
            const response = await fetch(`${this.baseUrl}/chat`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({
                    query: query,
                    session_id: sessionId
                })
            });

            if (!response.ok) {
                throw new Error(`HTTP error! status: ${response.status}`);
            }

            // Handle streaming NDJSON response
            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '';

            while (true) {
                const { done, value } = await reader.read();

                if (done) {
                    console.log('Stream complete');
                    if (onComplete) onComplete();
                    break;
                }

                // Decode chunk and add to buffer
                buffer += decoder.decode(value, { stream: true });

                // Process complete JSON lines
                const lines = buffer.split('\n');
                buffer = lines.pop(); // Keep incomplete line in buffer

                for (const line of lines) {
                    if (line.trim() === '') continue;

                    try {
                        const data = JSON.parse(line);

                        // Handle different message types
                        if (data.type === 'token') {
                            if (onToken) onToken(data.content, data.node);
                        } else if (data.type === 'tool_result') {
                            if (onToolResult) onToolResult(data.tool_name, data.content);
                        } else if (data.done) {
                            if (onComplete) onComplete();
                        }
                    } catch (e) {
                        console.error('Error parsing JSON line:', line, e);
                    }
                }
            }

        } catch (error) {
            console.error('Error sending message:', error);
            if (onError) onError(error);
        }
    }

    /**
     * Initialize session with lead_id for returning users
     * @param {string} sessionId - New session ID
     * @param {string} leadId - Existing lead ID from localStorage
     */
    async initSession(sessionId, leadId) {
        try {
            const response = await fetch(`${this.baseUrl}/session/init`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({
                    session_id: sessionId,
                    lead_id: leadId
                })
            });

            const data = await response.json();
            console.log('Session initialized:', data);
            return data;
        } catch (error) {
            console.error('Error initializing session:', error);
            // Non-critical error, continue anyway
            return null;
        }
    }

    /**
     * Get session transcript (optional - for debugging)
     */
    async getTranscript(sessionId) {
        try {
            const response = await fetch(`${this.baseUrl}/session/${sessionId}/transcript`);
            return await response.json();
        } catch (error) {
            console.error('Error fetching transcript:', error);
            return null;
        }
    }

    /**
     * Health check
     */
    async checkHealth() {
        try {
            const response = await fetch(`${this.baseUrl}/health`);
            return response.ok;
        } catch (error) {
            console.error('Health check failed:', error);
            return false;
        }
    }
}

// Export for use in other modules
window.APIClient = APIClient;
