// Launch MSB first on rising edges, sample on falling edges of the forwarded clock.
module serializer8(input wire clk, rst_n, input wire [7:0] data, output wire tx, ready);
    reg [2:0] count;
    reg [7:0] shift;
    assign ready = count == 0;
    assign tx = shift[7];
    always @(posedge clk or negedge rst_n)
        if (!rst_n) begin count <= 0; shift <= 0; end
        else begin
            count <= count + 1'b1;
            shift <= ready ? data : {shift[6:0],1'b0};
        end
endmodule

module deserializer8(input wire clk, rst_n, rx, output reg [7:0] data, output reg valid);
    reg [2:0] count;
    reg [6:0] shift;
    always @(negedge clk or negedge rst_n)
        if (!rst_n) begin count <= 0; shift <= 0; data <= 0; valid <= 0; end
        else begin
            shift <= {shift[5:0],rx};
            count <= count + 1'b1;
            valid <= count == 7;
            if (count == 7) data <= {shift,rx};
        end
endmodule
